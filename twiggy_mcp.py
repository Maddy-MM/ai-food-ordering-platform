"""Authenticated Streamable HTTP transport for the shared commerce operations."""
from typing import Literal

from fastapi import HTTPException, Request
from fastapi.security import HTTPBearer
from mcp import types
from mcp.server import Server
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

import commerce


class NoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class MenuRequest(NoArgs):
    restaurant_id: str = Field(min_length=1)


class PlaceRequest(NoArgs):
    confirmation_id: str = Field(min_length=1, max_length=128)
    confirmed: Literal[True] = True


class OrderRequest(NoArgs):
    order_id: str = Field(min_length=1)


class Dish(BaseModel):
    id: str
    restaurant_id: str
    name: str
    veg_type: Literal["veg", "egg", "nonveg"]
    jain_friendly: bool
    spice_level: int
    allergens: list[str]
    price: int
    prep_minutes: int
    rating: float
    eta_minutes: int


class Restaurant(BaseModel):
    id: str
    name: str
    city: str
    cuisine: str
    rating: float
    is_open: bool
    travel_minutes: int
    dishes: list[Dish]


class Results(BaseModel):
    restaurants: list[Restaurant]


class Item(Dish):
    quantity: int


class Cart(BaseModel):
    items: list[Item]
    total: int
    eta_minutes: int | None
    version: int
    limits: commerce.Limits
    restaurant_id: str | None = None


class Receipt(Cart):
    address: str


class Preview(BaseModel):
    confirmation_id: str
    expires_at: float
    receipt: Receipt
    second: bool
    requires_extra_confirmation: bool
    status: Literal["AWAITING_CONFIRMATION", "AWAITING_SECOND_CONFIRMATION"]


class Order(BaseModel):
    order_id: str
    status: Literal["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED", "CANCELLED"]
    receipt: Receipt


class Placement(BaseModel):
    status: Literal["PLACED", "AWAITING_SECOND_CONFIRMATION"]
    receipt: Receipt
    order_id: str | None = None
    confirmation_id: str | None = None
    expires_at: float | None = None
    second: bool | None = None
    requires_extra_confirmation: bool | None = None


TOOLS = {
    "search_restaurants": (commerce.Filters, Results,
        "Find open restaurants in the caller's city. Filter matching dishes by cuisine, veg, "
        "spice (1-5), max_price in rupees, restaurant min_rating and max_eta in minutes."),
    "get_menu": (MenuRequest, Restaurant, "Read the profile-compatible menu by restaurant_id."),
    "add_to_cart": (commerce.Edit, Cart,
        "Add a dish. Pass request diet, allergens, budget and max_eta again after search. "
        "Use operation set for exact quantity (zero removes), swap with replace_id to replace a line."),
    "view_cart": (NoArgs, Cart, "Show the signed-in user's current cart and total in rupees."),
    "preview_order": (NoArgs, Preview,
        "Review the cart and obtain a five-minute confirmation_id. Show the receipt and wait for yes."),
    "place_order": (PlaceRequest, Placement,
        "Only after explicit yes, submit the latest confirmation_id. If AWAITING_SECOND_CONFIRMATION, "
        "show the amount, ask again and submit the new ID only after another yes."),
    "track_order": (OrderRequest, Order, "Read your order status and original receipt."),
    "cancel_order": (OrderRequest, Order, "Cancel your order before preparation starts."),
}


class MCPService:
    def __init__(self, authenticate, engine):
        self.authenticate = authenticate
        self.engine = engine
        self.bearer = HTTPBearer(auto_error=False)
        self.server = Server("twiggy-commerce")
        self.manager = StreamableHTTPSessionManager(
            app=self.server, stateless=True, json_response=True
        )
        self.server.list_tools()(self.list_tools)
        self.server.call_tool()(self.call_tool)

    async def __call__(self, scope, receive, send):
        request = Request(scope)
        credentials = await self.bearer(request)
        request.state.caller = await run_in_threadpool(self.authenticate, credentials)
        await self.manager.handle_request(scope, receive, send)

    async def list_tools(self):
        return [
            types.Tool(name=name, description=description,
                       inputSchema=inputs.model_json_schema(),
                       outputSchema=outputs.model_json_schema())
            for name, (inputs, outputs, description) in TOOLS.items()
        ]

    async def call_tool(self, name, arguments):
        if name not in TOOLS:
            raise ValueError("Unknown Twiggy tool")
        inputs, outputs, _ = TOOLS[name]
        caller = self.server.request_context.request.state.caller
        try:
            args = inputs.model_validate(arguments)
            data = await run_in_threadpool(self.execute, name, caller, args)
            return outputs.model_validate(data).model_dump(mode="json", exclude_unset=True)
        except HTTPException as exc:
            raise ValueError(exc.detail) from None
        except ValidationError:
            raise ValueError("Invalid fields for this operation") from None
        except SQLAlchemyError:
            raise ValueError("Commerce database unavailable") from None

    def execute(self, name, caller, args):
        if name == "add_to_cart":
            return commerce.edit_cart(self.engine, caller, args)
        if name == "preview_order":
            return commerce.checkout(self.engine, caller)
        if name == "place_order":
            approval = commerce.Approval(confirmation_id=args.confirmation_id, confirmed=args.confirmed)
            return commerce.checkout(self.engine, caller, approval)
        if name in ("track_order", "cancel_order"):
            return commerce.order_status(self.engine, caller, args.order_id, cancel=name == "cancel_order")
        with self.engine.connect() as conn:
            if name == "view_cart":
                return commerce.view_cart(conn, caller)
            if name == "get_menu":
                return commerce.catalogue(conn, caller, commerce.Filters(), args.restaurant_id)
            return {"restaurants": commerce.catalogue(conn, caller, args)}
