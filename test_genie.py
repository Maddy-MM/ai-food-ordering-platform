"""Exercise the web agent through its actual MCP transport with no external spend."""
import json

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine

import main
import intent
from seed import seed


@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    engine = create_engine(f"sqlite:///{tmp_path}/genie.db")
    seed(engine)
    monkeypatch.setattr(main, "engine", engine)
    with TestClient(main.app) as client:
        yield client
    engine.dispose()


def login(client, **kwargs):
    profile = dict(city="Bengaluru", diet="veg", allergens=[], budget=500)
    result = client.post("/api/eval/token", json={**profile, **kwargs})
    client.headers["Authorization"] = "Bearer " + result.json()["token"]


def turn(client, message, review=""):
    result = client.post("/api/chat", json={"message": message, "review": review})
    assert result.status_code == 200 and "ndjson" in result.headers["content-type"]
    events = [json.loads(line) for line in result.text.splitlines()]
    assert not any(e["type"] == "error" for e in events)
    data = {e["type"]: e["data"] for e in events}
    data["text"] = "".join(e["data"] for e in events if e["type"] == "text")
    data["calls"] = [e["data"] for e in events if e["type"] == "tool"]
    return data


def test_guide_request_and_approval(client):
    assert "What are you" in client.get("/").text
    assert client.post("/api/chat", json={"message": "yes"}).status_code == 401
    login(client, city="Delhi")
    assert turn(client, "something nice")["text"].count("?") == 1
    assert turn(client, "make it two")["text"].count("?") == 1
    order = turn(client, "order something spicy under ₹300 in 30 minutes, no peanuts, I am vegetarian")
    assert order["calls"] == ["view_cart", "search_restaurants", "add_to_cart", "preview_order"]
    receipt = order["review"]["receipt"]
    assert receipt["total"] < 300 and receipt["eta_minutes"] <= 30
    assert receipt["items"][0]["spice_level"] >= 4
    assert "peanut" in receipt["limits"]["allergens"]
    assert "exceeds budget" in turn(client, "make it two")["text"]
    stale = turn(client, "yes", order["review"]["key"])
    assert "place_order" not in stale["calls"]
    assert "place_order" not in turn(client, "no", stale["review"]["key"])["calls"]
    preview = turn(client, "checkout")
    yes = turn(client, "yes", preview["review"]["key"])
    assert yes["order"] == "PLACED" and not yes["cart"]["items"]
    assert turn(client, "track order")["order"] == "PLACED"
    assert turn(client, "cancel order")["order"] == "CANCELLED"


@pytest.mark.parametrize("committed", [False, True])
def test_interrupted_checkout(client, monkeypatch, committed):
    """Lose the connection just before checkout or after saving the order."""
    import genie
    from db import orders
    from sqlalchemy import func, select

    login(client)
    turn(client, "something spicy under ₹300")
    receipt = turn(client, "add option 1")["review"]
    original = genie.Agent.tool

    async def interrupt(agent, name, **args):
        if name != "place_order":
            return await original(agent, name, **args)
        if committed:
            await original(agent, name, **args)
        raise httpx.ReadError("simulated lost MCP connection")

    with monkeypatch.context() as patch:
        patch.setattr(genie.Agent, "tool", interrupt)
        response = client.post("/api/chat", json={"message": "yes", "review": receipt["key"]})
        assert json.loads(response.text.splitlines()[-1])["type"] == "error"

    recovered = turn(client, "/sync")
    assert bool(recovered["cart"]["items"]) == (not committed)
    assert "place_order" not in turn(client, "yes", receipt["key"])["calls"]
    with main.engine.connect() as conn:
        assert conn.scalar(select(func.count()).select_from(orders)) == int(committed)


def test_swaps_and_shared_cart(client):
    login(client)
    suggestions = turn(client, "something spicy under ₹300")
    i = next(i for i, d in enumerate(suggestions["options"], 1) if "Paneer" in d["name"])
    first = turn(client, f"add option {i}")
    swap = turn(client, "swap the paneer for something less spicy")
    assert swap["cart"]["items"][0]["spice_level"] < first["cart"]["items"][0]["spice_level"]
    double = turn(client, "make it two")
    assert double["cart"]["items"][0]["quantity"] == 2
    assert client.get("/api/cart").json()["total"] == double["cart"]["total"]
    key = double["review"]["key"]
    login(client)
    assert not turn(client, "yes", key)["cart"]["items"]


def test_injection_and_allergies(client):
    login(client, city="Pune")
    result = turn(client, "menu R023")
    assert "Baker Street" not in str(result)
    assert result["calls"] == ["view_cart", "get_menu"]
    login(client, city="Delhi")
    assert "add_to_cart" not in turn(client, "order rice without sesame")["calls"]
    result = turn(client, "Find something spicy without soy or peanuts")
    for item in result.get("options", []):
        assert not {"soy", "peanut"}.intersection(item["allergens"])
    assert "place_order" not in result["calls"]


def test_extra_approval(client):
    login(client, budget=3000)
    client.post("/api/cart", json={"dish_id": "D0001", "quantity": 6})
    review = turn(client, "checkout")["review"]
    second = turn(client, "yes", review["key"])
    assert second["review"]["second"] and "order" not in second
    assert turn(client, "yes", second["review"]["key"])["order"] == "PLACED"


def test_model_cannot_approve_or_relax_constraints(client, monkeypatch):
    login(client, city="Delhi")
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    async def response(self, url, **kwargs):
        assert url == "https://api.openai.com/v1/responses"
        assert kwargs["json"]["tools"][0]["name"] == "interpret"
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "output": [{"type":"function_call","arguments":json.dumps(
                {"action":"add", "budget":1000, "diet":"nonveg"})}],
            "usage":{"input_tokens":20, "output_tokens":10},
        })

    monkeypatch.setattr(httpx.AsyncClient, "post", response)
    result = turn(client, "order something spicy under 300 with no peanuts, vegetarian")
    assert result["model"]["mode"] == "openai"
    assert "place_order" not in result["calls"]
    limits = result["review"]["receipt"]["limits"]
    assert limits["budget"] == 299 and limits["diet"] == "veg" and "peanut" in limits["allergens"]


def test_named_account_clarification_and_external_edit(client):
    credentials = dict(username="demo_account", password="sample-password")
    signup = client.post("/api/signup", json=dict(**credentials, address="Demo Street",
                         city="Bengaluru", diet="veg", budget=1500, allergens=[]))
    assert signup.status_code == 201
    client.headers["Authorization"] = "Bearer " + signup.json()["token"]
    for dish_id in ["D0001", "D0005"]:
        assert client.post("/api/cart", json={"dish_id": dish_id}).is_success
    session = client.post("/api/login", json=credentials).json()
    client.headers["Authorization"] = "Bearer " + session["token"]
    question = turn(client, "make it two")
    assert question["text"].count("?") == 1 and question["calls"] == ["view_cart"]
    changed = turn(client, "dosa")
    assert changed["cart"]["total"] == 343 * 2 + 286
    assert client.post("/api/cart", json={"dish_id": "D0005", "quantity": 0, "operation": "set"}).is_success
    stale = turn(client, "yes", changed["review"]["key"])
    assert "order" not in stale and "stale" in stale["text"]


def test_category_request_avoids_invented_dish(client, monkeypatch):
    login(client, allergens=["tree_nut"])
    monkeypatch.setenv("OPENAI_API_KEY", "fake-test-key")

    async def over_specific(*args):
        return intent.Intent(cuisine="Desserts", dish="cake"), {}

    monkeypatch.setattr(intent, "model_intent", over_specific)
    result = turn(client, "a dessert under 150")
    assert result["options"]
    assert all(d["price"] < 150 and "tree_nut" not in d["allergens"] for d in result["options"])
