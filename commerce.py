"""Shared catalogue, cart and checkout rules for authenticated callers."""
import math
import secrets
import time
from contextlib import contextmanager
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator
from sqlalchemy import select

from db import carts, dishes, locations, orders, restaurants, users

CENTRES = {
    "Delhi": (28.6139, 77.2090), "Mumbai": (19.0760, 72.8777),
    "Bengaluru": (12.9716, 77.5946), "Hyderabad": (17.3850, 78.4867),
    "Chennai": (13.0827, 80.2707), "Pune": (18.5204, 73.8567),
}
DIETS = {
    "nonveg": {"veg", "egg", "nonveg"}, "eggetarian": {"veg", "egg"},
    "veg": {"veg"}, "jain": {"veg"},
}
ALLERGENS = {"peanut", "tree_nut", "egg", "soy", "shellfish", "gluten", "dairy"}
ALIASES = {
    "peanuts": "peanut", "groundnut": "peanut", "groundnuts": "peanut",
    "eggs": "egg", "milk": "dairy", "soya": "soy", "soybean": "soy",
    "tree_nuts": "tree_nut", "treenuts": "tree_nut", "tree-nuts": "tree_nut",
    "tree-nut": "tree_nut", "treenut": "tree_nut",
}


class Limits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    diet: Literal["veg", "jain", "eggetarian", "nonveg"] | None = None
    allergens: list[str] = Field(default_factory=list, max_length=50)
    budget: int | None = Field(None, ge=0)
    max_eta: int | None = Field(None, ge=0)


class Filters(Limits):
    cuisine: str | None = None
    veg: bool | None = None
    max_price: int | None = Field(None, ge=0)
    min_rating: float = Field(0, ge=0, le=5)
    min_spice: int = Field(1, ge=1, le=5)
    max_spice: int = Field(5, ge=1, le=5)


class Edit(Limits):
    dish_id: str = Field(min_length=1)
    quantity: int = Field(1, strict=True, ge=0, le=100)
    operation: Literal["add", "set", "swap"] = "add"
    replace_id: str | None = None

    @model_validator(mode="after")
    def valid_operation(self):
        if (self.operation == "swap") != bool(self.replace_id):
            raise ValueError("Only swaps require replace_id")
        if self.quantity == 0 and self.operation != "set":
            raise ValueError("Use set with zero to remove a dish")
        return self


class Approval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    confirmation_id: str = Field(min_length=1, max_length=128)
    confirmed: StrictBool


def restrictions(user, request, saved=None):
    """An edit can tighten an existing restriction, never silently relax it."""
    previous = saved or {}
    diets = [user["diet"], previous.get("diet"), request.diet]
    # These diets form nested sets. Jain adds a further flag to vegetarian.
    diet = next(name for name in ("jain", "veg", "eggetarian", "nonveg") if name in diets)
    avoided = set(previous.get("allergens", []))
    for value in user["allergens"] + request.allergens:
        label = "_".join(value.lower().split())
        if label in ("nut", "nuts"):
            avoided.update(("tree_nut", "peanut"))
        else:
            avoided.add(ALIASES.get(label, label))
    if avoided - ALLERGENS:
        raise HTTPException(422, "Cannot verify this allergy against the catalogue")
    budget = min(x for x in (user["budget"], previous.get("budget"), request.budget)
                 if x is not None)
    eta = min((x for x in (previous.get("max_eta"), request.max_eta) if x is not None),
              default=None)
    return dict(diet=diet, allergens=sorted(avoided), budget=budget, max_eta=eta)


def destination(conn, user):
    point = conn.execute(select(locations.c.lat, locations.c.lng).where(
        locations.c.user_id == user["id"])).first()
    return tuple(point) if point else CENTRES[user["city"]]


def travel_minutes(origin, shop):
    lat, lng, target, lon = map(math.radians, (*origin, shop["lat"], shop["lng"]))
    a = (math.sin((target - lat) / 2) ** 2
         + math.cos(lat) * math.cos(target) * math.sin((lon - lng) / 2) ** 2)
    km = 2 * 6371 * math.asin(math.sqrt(min(1, a)))
    return math.ceil(km * 60 / 25)


def conflict(item, limits):
    diet = limits["diet"]
    if item["veg_type"] not in DIETS[diet] or (diet == "jain" and not item["jain_friendly"]):
        return "Dish conflicts with diet"
    labels = set(item["allergens"])
    if labels - ALLERGENS or labels.intersection(limits["allergens"]):
        return "Dish conflicts with allergy restrictions"
    if limits["max_eta"] is not None and item["eta_minutes"] > limits["max_eta"]:
        return "Delivery exceeds time limit"
    if item["price"] > limits["budget"]:
        return "Dish exceeds budget"


def catalogue(conn, user, filters, restaurant_id=None):
    limits = restrictions(user, filters)
    origin = destination(conn, user)
    query = select(restaurants).where(restaurants.c.city == user["city"])
    if restaurant_id:
        query = query.where(restaurants.c.id == restaurant_id)
    else:
        query = query.where(restaurants.c.is_open)
    results = {}
    for shop in conn.execute(query).mappings():
        if filters.cuisine and shop["cuisine"].casefold() != filters.cuisine.strip().casefold():
            continue
        if shop["rating"] < filters.min_rating:
            continue
        # Free-form descriptions are untrusted and never enter the assistant context.
        public = {k: v for k, v in shop.items() if k != "description"}
        results[shop["id"]] = dict(public, travel_minutes=travel_minutes(origin, shop), dishes=[])
    if restaurant_id and not results:
        raise HTTPException(404, "Restaurant unavailable in this city")
    menu = select(dishes).where(dishes.c.restaurant_id.in_(results)).order_by(dishes.c.id)
    for row in conn.execute(menu).mappings():
        shop = results[row["restaurant_id"]]
        item = dict(row, eta_minutes=row["prep_minutes"] + shop["travel_minutes"])
        if conflict(item, limits):
            continue
        if filters.veg is not None and (item["veg_type"] == "veg") != filters.veg:
            continue
        if filters.max_price is not None and item["price"] > filters.max_price:
            continue
        if filters.min_spice <= item["spice_level"] <= filters.max_spice:
            shop["dishes"].append(item)
    if restaurant_id:
        return results[restaurant_id]
    return [shop for shop in results.values() if shop["dishes"]]


@contextmanager
def locked_account(engine, user):
    # Serialize writes even for the first cart, when there is no cart row to lock.
    with engine.begin() as conn:
        if engine.dialect.name == "sqlite":
            conn.exec_driver_sql("BEGIN IMMEDIATE")
        owner = conn.execute(select(users).where(users.c.id == user["id"])
                             .with_for_update()).mappings().one()
        yield conn, owner


def load_cart(conn, user):
    return conn.execute(select(carts).where(carts.c.user_id == user["id"])).mappings().first()


def summary(conn, user, quantities, limits, version, validate=True):
    if not quantities:
        return dict(items=[], total=0, eta_minutes=None, version=version, limits={})
    origin = destination(conn, user)
    query = select(dishes).where(dishes.c.id.in_(quantities)).order_by(dishes.c.id)
    if validate:
        query = query.with_for_update(read=True)
    rows = conn.execute(query).mappings().all()
    if len(rows) != len(quantities):
        raise HTTPException(409, "Dish no longer available")
    if len({row["restaurant_id"] for row in rows}) > 1:
        raise HTTPException(409, "Choose one restaurant per order")
    shop_query = select(restaurants).where(restaurants.c.id == rows[0]["restaurant_id"])
    if validate:
        shop_query = shop_query.with_for_update(read=True)
    shop = conn.execute(shop_query).mappings().one()
    if validate and (not shop["is_open"] or shop["city"] != user["city"]):
        raise HTTPException(409, "Restaurant closed or outside delivery city")
    travel = travel_minutes(origin, shop)
    items = []
    for row in rows:
        item = dict(row, quantity=quantities[row["id"]], eta_minutes=row["prep_minutes"] + travel)
        reason = conflict(item, limits)
        if validate and reason:
            raise HTTPException(409, reason)
        items.append(item)
    total = sum(item["price"] * item["quantity"] for item in items)
    if validate and total > limits["budget"]:
        raise HTTPException(409, f"Cart total {total} exceeds budget {limits['budget']}")
    return dict(items=items, total=total, restaurant_id=shop["id"], version=version,
                eta_minutes=max(item["eta_minutes"] for item in items), limits=limits)


def view_cart(conn, user):
    cart = load_cart(conn, user)
    if not cart:
        return summary(conn, user, {}, {}, 0)
    return summary(conn, user, cart["quantities"], cart["limits"], cart["version"], validate=False)


def edit_cart(engine, user, edit):
    with locked_account(engine, user) as (conn, owner):
        cart = load_cart(conn, owner)
        quantities = dict(cart["quantities"]) if cart else {}
        if edit.operation == "swap":
            if edit.replace_id not in quantities:
                raise HTTPException(404, "Replacement target missing")
            del quantities[edit.replace_id]
        if edit.quantity == 0:
            if edit.dish_id not in quantities:
                raise HTTPException(404, "Dish missing from cart")
            del quantities[edit.dish_id]
        else:
            prior = 0 if edit.operation == "set" else quantities.get(edit.dish_id, 0)
            quantities[edit.dish_id] = prior + edit.quantity
        limits = restrictions(owner, edit, cart["limits"] if cart else {}) if quantities else {}
        version = cart["version"] + 1 if cart else 1
        result = summary(conn, owner, quantities, limits, version)
        values = dict(quantities=quantities, limits=limits, version=version, preview=None)
        if cart:
            conn.execute(carts.update().where(carts.c.user_id == owner["id"]).values(**values))
        else:
            conn.execute(carts.insert().values(user_id=owner["id"], **values))
        return result


def update_preview(conn, owner, receipt, second=False):
    preview = dict(confirmation_id=secrets.token_urlsafe(32), expires_at=time.time() + 300,
                   receipt=receipt, second=second)
    conn.execute(carts.update().where(carts.c.user_id == owner["id"]).values(preview=preview))
    return {**preview, "requires_extra_confirmation": receipt["total"] > 2000,
            "status": "AWAITING_SECOND_CONFIRMATION" if second else "AWAITING_CONFIRMATION"}


def checkout(engine, user, approval=None):
    if approval is not None and not approval.confirmed:
        raise HTTPException(409, "Explicit confirmation required")
    with locked_account(engine, user) as (conn, owner):
        cart = load_cart(conn, owner)
        if not cart or not cart["quantities"]:
            raise HTTPException(409, "Empty cart")
        limits = restrictions(owner, Limits(), cart["limits"])
        receipt = summary(conn, owner, cart["quantities"], limits, cart["version"])
        receipt["address"] = owner["address"]
        if approval is None:
            return update_preview(conn, owner, receipt)
        preview = cart["preview"]
        now = time.time()
        if (not preview or approval.confirmation_id != preview["confirmation_id"]
                or now >= preview["expires_at"] or receipt != preview["receipt"]):
            raise HTTPException(409, "Invalid or stale confirmation. Preview again.")
        if receipt["total"] > 2000 and not preview["second"]:
            return update_preview(conn, owner, receipt, second=True)
        order_id = secrets.token_urlsafe(16)
        conn.execute(orders.insert().values(id=order_id, user_id=owner["id"],
                                           receipt=receipt, placed_at=now, cancelled=False))
        conn.execute(carts.delete().where(carts.c.user_id == owner["id"]))
        return dict(order_id=order_id, status="PLACED", receipt=receipt)


STAGES = ("PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED")


def order_status(engine, user, order_id, cancel=False):
    with locked_account(engine, user) as (conn, owner):
        match = (orders.c.id == order_id) & (orders.c.user_id == owner["id"])
        order = conn.execute(select(orders).where(match)).mappings().first()
        if not order:
            raise HTTPException(404, "Order not found")
        elapsed = max(0, time.time() - order["placed_at"])
        stage = STAGES[min(int(elapsed // 30), len(STAGES) - 1)]
        if order["cancelled"]:
            stage = "CANCELLED"
        elif cancel:
            if stage not in ("PLACED", "ACCEPTED"):
                raise HTTPException(409, "Preparation has already started")
            conn.execute(orders.update().where(match).values(cancelled=True))
            stage = "CANCELLED"
        return dict(order_id=order_id, status=stage, receipt=order["receipt"])
