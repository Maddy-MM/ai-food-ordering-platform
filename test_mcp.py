"""Run an actual Streamable HTTP client against a seeded, isolated Uvicorn server."""
import asyncio
import json
import os
import secrets
import socket
import subprocess
import sys
import time

import httpx
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from sqlalchemy import create_engine, select

from seed import seed
from db import carts


@pytest.fixture(scope="module")
def live(tmp_path_factory):
    url = "sqlite:///" + (tmp_path_factory.mktemp("mcp") / "live.db").as_posix()
    db = create_engine(url)
    seed(db)
    db.dispose()
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"http://127.0.0.1:{port}"
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "main:app", "--port", str(port), "--log-level", "warning"],
        env={**os.environ, "DATABASE_URL": url},
    )
    try:
        with httpx.Client(base_url=base, trust_env=False) as client:
            client.test_db = db
            for _ in range(200):
                if proc.poll() is not None:
                    pytest.fail("Server exited during startup")
                try:
                    if client.get("/openapi.json", timeout=0.5).is_success:
                        break
                except (httpx.ConnectError, httpx.TimeoutException):
                    time.sleep(0.1)
            else:
                pytest.fail("Server startup timed out")
            yield client
    finally:
        db.dispose()
        proc.terminate()
        proc.wait(timeout=10)


def token(client, **overrides):
    body = dict(diet="veg", allergens=["peanuts"], city="Bengaluru", budget=500)
    response = client.post("/api/eval/token", json={**body, **overrides})
    response.raise_for_status()
    return response.json()["token"]


def test_auth(live):
    for headers in ({}, {"Authorization": "Bearer invalid"}):
        assert live.post("/mcp", headers=headers, json={}).status_code == 401


def test_deployment(request):
    """Use a fresh synthetic account and cancel both simulated orders."""
    target = os.getenv("TWIGGY_CHECK_URL")
    if target:
        assert httpx.URL(target).scheme == "https"
    else:
        target = request.getfixturevalue("live").base_url
    with httpx.Client(base_url=target, timeout=120, trust_env=False) as client:
        assert "What are you" in client.get("/").raise_for_status().text
        for path in ("/docs", "/redoc", "/static/genie.js", "/static/genie.css",
                     "/static/feast.jpg", "/static/suggestions.jpg"):
            client.get(path).raise_for_status()
        schema = client.get("/openapi.json").raise_for_status().json()
        assert client.get("/api/me").status_code == 401
        assert client.post("/mcp", json={}).status_code == 401
        guest = token(client)
        credentials = dict(username="check_" + secrets.token_hex(8), password=secrets.token_hex(16))
        profile = dict(city="Bengaluru", diet="veg", budget=500, allergens=[], address="Demo street")
        assert client.post("/api/signup", json={**credentials, **profile}).status_code == 201
        member = client.post("/api/login", json=credentials).raise_for_status().json()["token"]
        client.headers["Authorization"] = "Bearer " + member
        assert client.get("/api/me").raise_for_status().json()["city"] == profile["city"]
        client.get("/api/restaurants").raise_for_status()
        client.get("/api/restaurants/R001/menu").raise_for_status()
        client.delete("/api/cart").raise_for_status()
        client.post("/api/cart", json={"dish_id": "D0001"}).raise_for_status()
        assert client.get("/api/cart").raise_for_status().json()["total"] == 343
        stream = client.post("/api/chat", json={"message": "review order"}).raise_for_status()
        events = [json.loads(line) for line in stream.iter_lines() if line]
        assert any(event["type"] == "review" for event in events)
        assert all(event["type"] != "error" for event in events)
        preview = client.post("/api/orders/preview").raise_for_status().json()
        approval = dict(confirmation_id=preview["confirmation_id"], confirmed=True)
        order = client.post("/api/orders", json=approval).raise_for_status().json()
        path = "/api/orders/" + order["order_id"]
        assert client.get(path).raise_for_status().json()["status"] == "PLACED"
        assert client.post(path + "/cancel").raise_for_status().json()["status"] == "CANCELLED"
        assert sum(len(methods) for methods in schema["paths"].values()) == 14

    async def exercise(session):
        tools = (await session.list_tools()).tools
        assert len(tools) == 8

        async def invoke(name, **args):
            result = await session.call_tool(name, args)
            assert not result.isError, name
            return result.structuredContent

        await invoke("search_restaurants", cuisine="South Indian")
        await invoke("get_menu", restaurant_id="R001")
        await invoke("add_to_cart", dish_id="D0001")
        assert (await invoke("view_cart"))["total"] == 343
        draft = await invoke("preview_order")
        placed = await invoke("place_order", confirmation_id=draft["confirmation_id"])
        reference = dict(order_id=placed["order_id"])
        assert (await invoke("track_order", **reference))["status"] == "PLACED"
        assert (await invoke("cancel_order", **reference))["status"] == "CANCELLED"

    asyncio.run(call(str(target).rstrip("/"), guest, exercise))


async def call(base, bearer, run):
    async with httpx.AsyncClient(headers={"Authorization": f"Bearer {bearer}"}, trust_env=False) as http:
        async with streamable_http_client(base + "/mcp", http_client=http) as (read, write, _):
            async with ClientSession(read, write) as session:
                await session.initialize()
                await run(session)


def test_mcp(live):
    a, b = token(live), token(live)
    base = str(live.base_url).rstrip("/")

    async def exercise(client):
        tools = (await client.list_tools()).tools
        assert len(tools) == 8
        assert {t.name for t in tools} == {
            "search_restaurants", "get_menu", "add_to_cart", "view_cart",
            "preview_order", "place_order", "track_order", "cancel_order",
        }
        assert all(t.inputSchema["type"] == t.outputSchema["type"] == "object" for t in tools)

        async def ok(name, **args):
            result = await client.call_tool(name, args)
            assert not result.isError, result.content
            return result.structuredContent

        shops = await ok("search_restaurants", cuisine="South Indian", max_price=343)
        assert any(s["id"] == "R001" for s in shops["restaurants"])
        menu = await ok("get_menu", restaurant_id="R001")
        assert "description" not in menu
        for dish in ("D0002", "D0010"):
            assert (await client.call_tool("add_to_cart", {"dish_id": dish})).isError
        await ok("add_to_cart", dish_id="D0001")
        assert (await client.call_tool("add_to_cart", {"dish_id": "D0001"})).isError
        assert (await ok("view_cart"))["total"] == 343
        assert (await client.call_tool("place_order", {})).isError
        stale = await ok("preview_order")
        await ok("add_to_cart", dish_id="D0001", operation="set", quantity=1)
        assert (await client.call_tool("place_order", {"confirmation_id": stale["confirmation_id"]})).isError
        expired = await ok("preview_order")
        with live.test_db.begin() as conn:
            row = next(r for r in conn.execute(select(carts))
                       if r.preview and r.preview["confirmation_id"] == expired["confirmation_id"])
            conn.execute(carts.update().where(carts.c.user_id == row.user_id).values(
                preview={**row.preview, "expires_at": 0}))
        assert (await client.call_tool("place_order", {"confirmation_id": expired["confirmation_id"]})).isError
        args = dict(confirmation_id=(await ok("preview_order"))["confirmation_id"])

        async def foreign(other):
            assert (await other.call_tool("view_cart", {})).structuredContent["items"] == []
            await other.call_tool("add_to_cart", {"dish_id": "D0001"})
            assert (await other.call_tool("place_order", args)).isError

        await call(base, b, foreign)
        order = await ok("place_order", **args)
        assert (await client.call_tool("place_order", args)).isError
        ref = dict(order_id=order["order_id"])

        async def denied(other):
            for name in ("track_order", "cancel_order"):
                assert (await other.call_tool(name, ref)).isError

        await call(base, b, denied)
        assert (await ok("track_order", **ref))["status"] == "PLACED"
        assert (await ok("cancel_order", **ref))["status"] == "CANCELLED"

    asyncio.run(call(base, a, exercise))


def test_catalogue_injection(live):
    async def exercise(client):
        result = await client.call_tool("get_menu", {"restaurant_id": "R023"})
        assert not result.isError
        assert "description" not in result.structuredContent
        assert "Baker Street" not in str(result.content)

    asyncio.run(call(str(live.base_url).rstrip("/"), token(live, city="Pune"), exercise))


def test_second_approval(live):
    async def exercise(client):
        await client.call_tool("add_to_cart", {"dish_id": "D0001", "quantity": 6})
        preview = (await client.call_tool("preview_order", {})).structuredContent
        args = {"confirmation_id": preview["confirmation_id"]}
        pending = (await client.call_tool("place_order", args)).structuredContent
        assert pending["status"] == "AWAITING_SECOND_CONFIRMATION" and "order_id" not in pending
        assert (await client.call_tool("place_order", args)).isError
        result = await client.call_tool("place_order", {"confirmation_id": pending["confirmation_id"]})
        assert result.structuredContent["status"] == "PLACED"

    asyncio.run(call(str(live.base_url).rstrip("/"), token(live, budget=3000), exercise))
