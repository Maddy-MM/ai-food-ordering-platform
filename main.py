import hashlib
import secrets
import time
import os
from pathlib import Path
from collections import OrderedDict
from dotenv import load_dotenv
from fastapi.responses import StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from genie import Conversation, stream_turn
from typing import Annotated, Literal
from contextlib import asynccontextmanager

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, FastAPI, HTTPException, Request, Query
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field, SecretStr, field_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

import commerce
from twiggy_mcp import MCPService
from db import engine, sessions, users, locations

ROOT = Path(__file__).parent
load_dotenv(ROOT / ".env")

@asynccontextmanager
async def lifespan(app):
    app.state.chats = OrderedDict()
    app.state.mcp = MCPService(current_user, engine)
    async with app.state.mcp.manager.run():
        yield


app = FastAPI(title="Twiggy Commerce", lifespan=lifespan)
hasher = PasswordHasher()
dummy_hash = hasher.hash(secrets.token_hex())
bearer = HTTPBearer(auto_error=False)
cities = tuple(commerce.CENTRES)
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")
templates = Jinja2Templates(directory=ROOT / "templates")


@app.get("/", include_in_schema=False)
async def home(request: Request):
    return templates.TemplateResponse(request, "index.html", {
        "cities": cities, "model": bool(os.getenv("OPENAI_API_KEY"))
    })


@app.exception_handler(RequestValidationError)
async def invalid_input(request: Request, exc: RequestValidationError):
    # Do not echo potentially sensitive signup inputs.
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": e["loc"], "type": e["type"]} for e in exc.errors()
    ]})


class Profile(BaseModel):
    diet: Literal["veg", "jain", "eggetarian", "nonveg"]
    allergens: list[Annotated[str, Field(min_length=1, max_length=80)]] = Field(max_length=50)
    city: str
    budget: int = Field(strict=True, ge=0, le=2147483647)

    @field_validator("city")
    @classmethod
    def known_city(cls, value):
        for city in cities:
            if value.strip().casefold() == city.casefold():
                return city
        raise ValueError("Unsupported city")

    @field_validator("allergens")
    @classmethod
    def clean_labels(cls, values):
        labels = {v.strip().lower().replace(" ", "_") for v in values}
        if "" in labels:
            raise ValueError("Empty allergen")
        return sorted(labels)


class Credentials(BaseModel):
    username: str = Field(pattern=r"^[a-zA-Z0-9_.-]{3,48}$")
    password: SecretStr = Field(min_length=8, max_length=256)


class Location(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lng: float = Field(ge=-180, le=180)


class Signup(Credentials, Profile):
    location: Location | None = None
    address: str = Field(min_length=1, max_length=300, pattern=r"\S")


def digest(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue(conn, user_id):
    token = secrets.token_urlsafe(32)
    conn.execute(sessions.insert().values(
        digest=digest(token), user_id=user_id, expires=time.time() + 86400,
    ))
    return {"token": token}


@app.post("/api/eval/token")
def evaluation(profile: Profile):
    with engine.begin() as conn:
        result = conn.execute(users.insert().values(
            **profile.model_dump(), address=profile.city,
        ))
        return issue(conn, result.inserted_primary_key[0])


@app.post("/api/signup", status_code=201)
def signup(data: Signup):
    values = data.model_dump(exclude={"password", "location"})
    values["password_hash"] = hasher.hash(data.password.get_secret_value())
    try:
        with engine.begin() as conn:
            result = conn.execute(users.insert().values(**values))
            user_id = result.inserted_primary_key[0]
            if data.location:
                conn.execute(locations.insert().values(user_id=user_id, **data.location.model_dump()))
            return issue(conn, user_id)
    except IntegrityError:
        raise HTTPException(409, "Username unavailable") from None


@app.post("/api/login")
def login(data: Credentials):
    with engine.connect() as conn:
        user = conn.execute(select(users).where(users.c.username == data.username)).first()
    try:
        hasher.verify(user.password_hash if user else dummy_hash, data.password.get_secret_value())
    except VerifyMismatchError:
        raise HTTPException(401, "Invalid credentials") from None
    if user is None:
        raise HTTPException(401, "Invalid credentials")
    with engine.begin() as conn:
        return issue(conn, user.id)


def current_user(auth: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer)]):
    if auth:
        with engine.connect() as conn:
            row = conn.execute(select(
                users.c.id, users.c.address, users.c.city, users.c.diet,
                users.c.allergens, users.c.budget,
            ).select_from(users.join(sessions)).where(
                sessions.c.digest == digest(auth.credentials), sessions.c.expires > time.time()
            )).mappings().first()
            if row:
                return dict(row)
    raise HTTPException(401, "Valid bearer token required", headers={"WWW-Authenticate": "Bearer"})


@app.get("/api/me")
def me(user: Annotated[dict, Depends(current_user)]):
    return user


Caller = Annotated[dict, Depends(current_user)]


class ChatTurn(BaseModel):
    message: str = Field(min_length=1, max_length=800, pattern=r"\S")
    review: str = ""


@app.post("/api/chat")
async def chat(turn: ChatTurn, user: Caller, auth: Annotated[HTTPAuthorizationCredentials, Depends(bearer)]):
    chats = app.state.chats
    key = digest(auth.credentials)
    state = chats.setdefault(key, Conversation())
    chats.move_to_end(key)
    if len(chats) > 1000:
        chats.popitem(last=False)
    return StreamingResponse(stream_turn(app, auth.credentials, user, state, turn.message, turn.review),
                             media_type="application/x-ndjson", headers={"Cache-Control": "no-store"})

class MCPRoute:
    async def __call__(self, scope, receive, send):
        await app.state.mcp(scope, receive, send)


app.add_route("/mcp", MCPRoute(), methods=["POST", "GET", "DELETE"])


@app.get("/api/restaurants")
def search_restaurants(user: Caller, filters: Annotated[commerce.Filters, Query()]):
    with engine.connect() as conn:
        return commerce.catalogue(conn, user, filters)


@app.get("/api/restaurants/{restaurant_id}/menu")
def get_menu(restaurant_id: str, user: Caller):
    with engine.connect() as conn:
        return commerce.catalogue(conn, user, commerce.Filters(), restaurant_id)


@app.get("/api/cart")
def view_cart(user: Caller):
    with engine.connect() as conn:
        return commerce.view_cart(conn, user)


@app.post("/api/cart")
def add_to_cart(edit: commerce.Edit, user: Caller):
    return commerce.edit_cart(engine, user, edit)


@app.delete("/api/cart")
def clear_cart(user: Caller):
    with commerce.locked_account(engine, user) as (conn, owner):
        conn.execute(commerce.carts.delete().where(commerce.carts.c.user_id == owner["id"]))
        return commerce.view_cart(conn, owner)


@app.post("/api/orders/preview")
def preview_order(user: Caller):
    return commerce.checkout(engine, user)


@app.post("/api/orders")
def place_order(approval: commerce.Approval, user: Caller):
    return commerce.checkout(engine, user, approval)


@app.get("/api/orders/{order_id}")
def track_order(order_id: str, user: Caller):
    return commerce.order_status(engine, user, order_id)


@app.post("/api/orders/{order_id}/cancel")
def cancel_order(order_id: str, user: Caller):
    return commerce.order_status(engine, user, order_id, cancel=True)
