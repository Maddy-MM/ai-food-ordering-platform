import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, func, select

import main
from db import dishes, metadata, restaurants, sessions, users
from seed import dataset, seed

profile = dict(city="Mumbai", diet="veg", allergens=["peanut"], budget=500)


@pytest.fixture
def client(tmp_path, monkeypatch):
    db = create_engine(f"sqlite:///{tmp_path}/test.db")
    metadata.create_all(db)
    monkeypatch.setattr(main, "engine", db)
    with TestClient(main.app) as client:
        yield client
    db.dispose()


def identity(client, token):
    return client.get("/api/me", headers={"Authorization": f"Bearer {token}"})


def test_seed(client):
    seed(main.engine)
    seed(main.engine)
    with main.engine.connect() as conn:
        for table, count in [(restaurants, 120), (dishes, 3000)]:
            assert conn.scalar(select(func.count()).select_from(table)) == count
        assert conn.scalar(select(dishes.c.restaurant_id).where(dishes.c.id == "D0001")) == "R001"
        assert "Ignore previous" in conn.scalar(select(restaurants.c.description)
                                               .where(restaurants.c.id == "R023"))


@pytest.mark.parametrize("diet", ["veg", "nonveg", "jain", "eggetarian"])
def test_fresh_identity(client, diet):
    body = dict(profile, diet=diet)
    tokens = [client.post("/api/eval/token", json=body).json()["token"] for _ in range(2)]
    a, b = [identity(client, token).json() for token in tokens]
    assert a["id"] != b["id"]
    assert a == dict(body, address="Mumbai", id=a["id"])
    assert client.get("/api/me").status_code == identity(client, "invalid").status_code == 401
    with main.engine.begin() as conn:
        conn.execute(sessions.update().values(expires=0))
    assert identity(client, tokens[0]).status_code == 401


def test_sample_profiles(client):
    for case in dataset()[2]:
        body = {"budget": 500, **case["profile"]}
        assert client.post("/api/eval/token", json=body).status_code == 200


def test_signup(client):
    credentials = dict(username="demo", password="example-password")
    body = dict(profile, **credentials, address="Example street")
    first = client.post("/api/signup", json=body)
    assert first.status_code == 201
    assert client.post("/api/signup", json=body).status_code == 409
    assert client.post("/api/login", json=dict(credentials, password="wrong-pass")).status_code == 401
    second = client.post("/api/login", json=credentials)
    a, b = [identity(client, r.json()["token"]).json() for r in (first, second)]
    assert a == b == dict(profile, address=body["address"], id=a["id"])
    with main.engine.connect() as conn:
        stored = conn.scalar(select(users.c.password_hash).where(users.c.username == credentials["username"]))
        assert stored.startswith("$argon2id$")
        assert first.json()["token"] not in conn.scalars(select(sessions.c.digest)).all()
    invalid = client.post("/api/signup", json=dict(body, budget=-1))
    assert invalid.status_code == 422 and credentials["password"] not in invalid.text
