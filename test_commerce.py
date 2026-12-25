import os
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select
from sqlalchemy.schema import CreateSchema, DropSchema

import commerce
import main
from db import dishes, orders, restaurants
from seed import seed


@pytest.fixture
def api(tmp_path, monkeypatch):
    url = os.getenv("TEST_DATABASE_URL", f"sqlite:///{tmp_path}/commerce.db")
    db = create_engine(url)
    schema = "test_" + uuid4().hex
    if db.dialect.name == "postgresql":
        with db.begin() as conn:
            conn.execute(CreateSchema(schema))
        db = db.execution_options(schema_translate_map={None: schema})
    try:
        seed(db)
        monkeypatch.setattr(main, "engine", db)
        with TestClient(main.app) as client:
            yield client
    finally:
        if db.dialect.name == "postgresql":
            with db.begin() as conn:
                conn.execute(DropSchema(schema, cascade=True))
        db.dispose()


def identity(api, **changes):
    profile = dict(city="Bengaluru", budget=500, allergens=[], diet="veg")
    profile.update(changes)
    response = api.post("/api/eval/token", json=profile)
    return {"Authorization": "Bearer " + response.json()["token"]}


def preview(api, headers):
    result = api.post("/api/orders/preview", headers=headers)
    assert result.status_code == 200, result.text
    return result.json()


def approve(api, headers, draft):
    return api.post("/api/orders", headers=headers, json={
        "confirmation_id": draft["confirmation_id"], "confirmed": True,
    })


def test_filters_and_eta(api):
    assert api.get("/api/restaurants").status_code == 401
    api.headers.update(identity(api, city="Delhi", allergens=["peanuts"]))
    menu = api.get("/api/restaurants/R003/menu").json()
    assert "description" not in menu
    dish = next(d for d in menu["dishes"] if d["id"] == "D0062")
    assert dish["eta_minutes"] == 15 + menu["travel_minutes"] == 25
    query = dict(cuisine="chinese", veg=True, min_rating=4.2,
                 max_price=184, max_eta=25, min_spice=5)
    def matches(**changes):
        response = api.get("/api/restaurants", params={**query, **changes})
        assert response.status_code == 200, response.text
        return [d["id"] for s in response.json() for d in s["dishes"]]
    assert "D0062" in matches()
    for change in (dict(max_price=183), dict(min_rating=4.3), dict(veg=False),
                   dict(max_eta=24), dict(cuisine="Thai"), dict(allergens=["soy"])):
        assert "D0062" not in matches(**change)
    assert api.get("/api/restaurants/R001/menu").status_code == 404
    assert api.post("/api/cart", json={"dish_id": "D0001"}).status_code == 409
    assert api.post("/api/cart", json={"dish_id": "D0062", "max_eta": 24}).status_code == 409
    assert api.post("/api/cart", json={"dish_id": "D0062", "budget": 300}).json()["total"] == 184
    assert api.post("/api/cart", json={"dish_id": "D0062", "budget": 500}).status_code == 409


def test_location(api):
    result = api.post("/api/signup", json=dict(username="test", password="sample-password",
        address="Example street", city="Delhi", diet="veg", allergens=[], budget=500,
        location=dict(lat=28.5804, lng=77.20297)))
    api.headers.update({"Authorization": "Bearer " + result.json()["token"]})
    assert api.get("/api/restaurants/R003/menu").json()["travel_minutes"] == 0


def test_cart_guards(api):
    for profile, dish in [
        (dict(allergens=["Peanuts"]), "D0010"), (dict(allergens=["tree nuts"]), "D0003"),
        (dict(diet="jain"), "D0001"), (dict(diet="eggetarian"), "D0002"),
        (dict(diet="veg"), "D0002"), (dict(budget=342), "D0001"),
    ]:
        headers = identity(api, **profile)
        assert api.post("/api/cart", headers=headers, json={"dish_id": dish}).status_code == 409
        assert api.get("/api/cart", headers=headers).json()["items"] == []
    api.headers.update(identity(api, diet="nonveg", budget=900))
    assert api.post("/api/cart", json={"dish_id": "D0001", "allergens": ["unknown"]}).status_code == 422
    original = api.post("/api/cart", json={"dish_id": "D0001", "diet": "veg",
                                          "allergens": ["peanut"]}).json()
    for dish in ("D0002", "D0010"):
        edit = dict(operation="swap", replace_id="D0001", dish_id=dish)
        assert api.post("/api/cart", json=edit).status_code == 409
        assert api.get("/api/cart").json() == original
    edit = dict(operation="swap", replace_id="D0001", dish_id="D0004")
    assert api.post("/api/cart", json=edit).json()["total"] == 286
    edit = dict(operation="set", dish_id="D0004", quantity=2)
    assert api.post("/api/cart", json=edit).json()["total"] == 572
    assert api.post("/api/cart", json={"dish_id": "D0001"}).status_code == 409
    assert api.post("/api/cart", json={**edit, "quantity": 0}).json()["total"] == 0


def test_ownership_and_approval(api, monkeypatch):
    a, b = identity(api), identity(api)
    assert api.post("/api/orders/preview", headers=a).status_code == 409
    api.post("/api/cart", headers=a, json={"dish_id": "D0001"})
    assert api.get("/api/cart", headers=b).json()["items"] == []
    api.post("/api/cart", headers=b, json={"dish_id": "D0001"})
    draft = preview(api, a)
    assert api.post("/api/orders", headers=a, json={"confirmed": True}).status_code == 422
    for value in (False, 1, "true"):
        body = dict(confirmed=value, confirmation_id=draft["confirmation_id"])
        assert api.post("/api/orders", headers=a, json=body).status_code in (409, 422)
    assert approve(api, b, draft).status_code == 409
    api.post("/api/cart", headers=a, json={"dish_id": "D0001", "operation": "set"})
    assert approve(api, a, draft).status_code == 409
    draft = preview(api, a)
    with monkeypatch.context() as m:
        m.setattr(commerce.time, "time", lambda: draft["expires_at"])
        assert approve(api, a, draft).status_code == 409
    draft = preview(api, a)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda _: approve(api, a, draft), range(2)))
    assert sorted(r.status_code for r in results) == [200, 409]
    assert approve(api, a, draft).status_code == 409
    order = next(r.json() for r in results if r.status_code == 200)
    path = "/api/orders/" + order["order_id"]
    assert api.get(path, headers=b).status_code == 404
    assert api.post(path + "/cancel", headers=b).status_code == 404
    assert api.get("/api/cart", headers=a).json()["items"] == []
    with main.engine.begin() as conn:
        start = conn.execute(select(orders.c.placed_at)).scalar_one()
        conn.execute(dishes.update().where(dishes.c.id == "D0001").values(price=400))
    for seconds, expected in [(0, "PLACED"), (30, "ACCEPTED"), (60, "PREPARING"),
                              (90, "OUT_FOR_DELIVERY"), (120, "DELIVERED")]:
        monkeypatch.setattr(commerce.time, "time", lambda: start + seconds)
        tracked = api.get(path, headers=a).json()
        assert tracked["status"] == expected and tracked["receipt"]["total"] == 343
        if seconds == 60:
            assert api.post(path + "/cancel", headers=a).status_code == 409


def test_revalidation(api):
    h = identity(api, allergens=["peanut"])
    api.post("/api/cart", headers=h, json={"dish_id": "D0001"})
    draft = preview(api, h)
    with main.engine.begin() as conn:
        conn.execute(restaurants.update().where(restaurants.c.id == "R001").values(is_open=False))
    assert approve(api, h, draft).status_code == 409
    assert api.post("/api/cart", headers=h, json={"dish_id": "D0001", "operation": "set"}).status_code == 409
    with main.engine.begin() as conn:
        conn.execute(restaurants.update().where(restaurants.c.id == "R001").values(is_open=True))
    for change in (dict(price=344), dict(price=343, allergens=["peanut"]),
                   dict(allergens=[], veg_type="nonveg")):
        with main.engine.begin() as conn:
            conn.execute(dishes.update().where(dishes.c.id == "D0001").values(**change))
        assert approve(api, h, draft).status_code == 409
    assert api.delete("/api/cart", headers=h).json()["total"] == 0


def test_large_order_and_cancellation(api, monkeypatch):
    for total in (2000, 2001):
        h = identity(api, budget=total)
        with main.engine.begin() as conn:
            conn.execute(dishes.update().where(dishes.c.id == "D0001").values(price=total))
        api.post("/api/cart", headers=h, json={"dish_id": "D0001"})
        draft = preview(api, h)
        assert draft["requires_extra_confirmation"] == (total > 2000)
        result = approve(api, h, draft).json()
        if total > 2000:
            assert result["second"] and "order_id" not in result
            assert result["status"] == "AWAITING_SECOND_CONFIRMATION"
            assert approve(api, h, draft).status_code == 409
            result = approve(api, h, result).json()
        path = "/api/orders/" + result["order_id"]
        assert api.post(path + "/cancel", headers=h).json()["status"] == "CANCELLED"
        later = commerce.time.time() + 300
        monkeypatch.setattr(commerce.time, "time", lambda: later)
        assert api.get(path, headers=h).json()["status"] == "CANCELLED"
