import os

from sqlalchemy import (
    JSON, Boolean, Column, Float, ForeignKey, Integer, MetaData, String, Table,
    create_engine,
)

engine = create_engine(os.getenv("DATABASE_URL", "sqlite:///twiggy.db"), pool_pre_ping=True)
metadata = MetaData()


def field(name, kind=String):
    return Column(name, kind, nullable=False)


restaurants = Table(
    "restaurants", metadata, Column("id", String, primary_key=True),
    field("name"), field("city"), field("cuisine"), field("description"),
    field("lat", Float), field("lng", Float), field("rating", Float),
    field("open_hours"), field("is_open", Boolean), field("price_band", Integer),
)
dishes = Table(
    "dishes", metadata, Column("id", String, primary_key=True),
    Column("restaurant_id", ForeignKey("restaurants.id"), nullable=False, index=True),
    field("name"), field("veg_type"), field("jain_friendly", Boolean),
    field("spice_level", Integer), field("allergens", JSON), field("price", Integer),
    field("prep_minutes", Integer), field("rating", Float),
)
users = Table(
    "users", metadata, Column("id", Integer, primary_key=True),
    Column("username", String, unique=True), Column("password_hash", String),
    field("address"), field("city"), field("diet"), field("allergens", JSON),
    field("budget", Integer),
)
sessions = Table(
    "sessions", metadata, Column("digest", String, primary_key=True),
    Column("user_id", ForeignKey("users.id"), nullable=False), field("expires", Float),
)

locations = Table(
    "locations", metadata, Column("user_id", ForeignKey("users.id"), primary_key=True),
    field("lat", Float), field("lng", Float),
)
carts = Table(
    "carts", metadata, Column("user_id", ForeignKey("users.id"), primary_key=True),
    field("quantities", JSON), field("limits", JSON), field("version", Integer),
    Column("preview", JSON),
)
orders = Table(
    "orders", metadata, Column("id", String, primary_key=True),
    Column("user_id", ForeignKey("users.id"), index=True, nullable=False),
    field("receipt", JSON), field("placed_at", Float), field("cancelled", Boolean),
)
