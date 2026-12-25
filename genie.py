"""Turn-by-turn Genie agent. All food and order operations go through /mcp."""
import asyncio
import json
import re
import secrets
import logging
from dataclasses import dataclass, field

import httpx
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from fastapi import HTTPException
from commerce import Limits, conflict, restrictions
from intent import Intent, interpret


@dataclass
class Conversation:
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    options: list = field(default_factory=list)
    limits: dict = field(default_factory=dict)
    previous: str = ""
    confirmation: str = ""
    review: str = ""
    order: str = ""
    pending: Intent | None = None


class Refusal(Exception):
    pass


def matches(name, query):
    return all(word in name.casefold() for word in query.casefold().split())


class Agent:
    def __init__(self, user, state, emit, session):
        self.user = user
        self.state = state
        self.emit = emit
        self.session = session

    async def tool(self, name, **args):
        self.emit("tool", name)
        result = await self.session.call_tool(name, args)
        if result.isError:
            raise Refusal(result.content[0].text)
        data = result.structuredContent
        if name in ("view_cart", "add_to_cart"):
            self.emit("cart", data)
        return data

    def show_preview(self, preview):
        self.state.confirmation = preview["confirmation_id"]
        self.state.review = secrets.token_urlsafe(18)
        self.emit("review", {"key": self.state.review, "receipt": preview["receipt"],
                             "second": preview["second"]})
        if preview["second"]:
            return "This order exceeds ₹2,000. Please confirm a second time. Place this order?"
        return "Please check your order above. Would you like me to place it?"

    async def preview(self):
        return self.show_preview(await self.tool("preview_order"))

    async def turn(self, message, review):
        state = self.state
        text = message.lower().strip().rstrip("!.")
        approved = text in {"yes", "yes please", "yes, please", "yes place the order"}
        confirmation = state.confirmation if review and review == state.review else ""
        state.confirmation = state.review = ""
        cart = await self.tool("view_cart")
        items = cart["items"]
        pending, state.pending = state.pending, None
        if text == "/reset":
            state.options, state.limits, state.previous = [], {}, ""
            return ""
        if text == "/sync":
            return ""
        if approved:
            if not confirmation:
                return await self.preview() if items else "What would you like to add first?"
            placed = await self.tool("place_order", confirmation_id=confirmation)
            if placed["status"] == "AWAITING_SECOND_CONFIRMATION":
                return self.show_preview(placed)
            state.order = placed["order_id"]
            state.limits, state.options, state.previous = {}, [], ""
            await self.tool("view_cart")
            self.emit("order", placed["status"])
            return f"Order placed for ₹{placed['receipt']['total']}. You can track it here."
        if text in {"no", "no thanks", "stop", "never mind"}:
            return "I’ll leave your cart as it is. No order was placed."
        if text in {"track", "track order", "track my order", "where is my order?", "cancel order", "cancel my order"}:
            if not state.order:
                return "There’s no order from this chat to manage yet."
            tool = "cancel_order" if text.startswith("cancel") else "track_order"
            result = await self.tool(tool, order_id=state.order)
            self.emit("order", result["status"])
            return "Your order is " + result["status"].replace("_", " ").lower() + "."
        if text in {"preview", "checkout", "place order", "place my order", "review order", "order now"}:
            return await self.preview() if items else "What would you like to add first?"
        if text in {"cart", "show my cart", "view cart"}:
            return f"Your cart total is ₹{cart['total']}." if items else "Your cart is empty."
        menu = re.fullmatch(r"(?:show (?:me )?(?:the )?)?menu (?:for )?(r\d{3})", text)
        if menu:
            shop = await self.tool("get_menu", restaurant_id=menu[1].upper())
            if not shop["is_open"]:
                return "This restaurant is closed. Would you like a different restaurant?"
            limits = restrictions(self.user, Limits(), cart["limits"])
            if state.limits:
                limits = restrictions(self.user, Limits(**limits), state.limits)
            state.options = [dict(d, restaurant=shop["name"], limits=limits, quantity=1)
                             for d in shop["dishes"] if not conflict(d, limits)]
            if not state.options:
                return "There are no matching dishes at this restaurant."
            self.emit("options", state.options)
            return f"Here’s the menu at {shop['name']}. Which dish would you like?"
        choice = re.fullmatch(r"(?:add|order|choose) (?:option )?([1-9]\d?|first|second|third)", text)
        if choice or text in ("add it", "order it", "add this", "add to cart"):
            index = 0
            if choice:
                rank = choice[1]
                index = int(rank)-1 if rank.isdigit() else ("first", "second", "third").index(rank)
            elif len(state.options) != 1:
                return "Which dish would you like to add?"
            if index >= len(state.options):
                return "Which dish should I look for?"
            option = state.options[index]
            return await self.add(option["id"], option["quantity"], option["limits"])
        edit = re.fullmatch(r"/set (d\d{4}) (\d{1,3})", text)
        if edit:
            dish, count = edit.groups()
            if not any(item["id"].lower() == dish for item in items):
                return "That dish is no longer in your cart."
            return await self.change(dish.upper(), int(count))
        if text in {"something nice", "something", "food", "order food", "i'm hungry", "i am hungry"}:
            return "What kind of food are you in the mood for?"
        state.options = []
        if pending and any(matches(item["name"], text) for item in items):
            plan = pending
            plan.target = text
        else:
            plan, info = await interpret(text, [d["name"] for d in items], state.previous)
            self.emit("model", info)
        if plan.action == "ask":
            return plan.question or "Which dish or cuisine would you like?"
        limits = restrictions(self.user, plan, cart["limits"])
        if state.limits:
            limits = restrictions(self.user, Limits(**limits), state.limits)
        if plan.action in ("set", "remove", "swap"):
            targets = [item for item in items if matches(item["name"], plan.target)]
            if len(targets) != 1:
                if items:
                    state.pending = plan
                return "Which dish should I change?" if items else "Which dish would you like to order?"
            target = targets[0]
            if plan.action != "swap":
                return await self.change(target["id"], 0 if plan.action == "remove" else plan.quantity, limits)
            plan.quantity = target["quantity"]
            if "less spicy" in text or "mild" in text:
                plan.max_spice = target["spice_level"] - 1
                if plan.max_spice < 1:
                    return "That dish is already at the lowest spice level. Should I find another mild dish?"
        else:
            target = None
        if not any((plan.dish, plan.cuisine, plan.restaurant, plan.diet, plan.budget is not None,
                    plan.min_spice > 1, plan.max_spice < 5, plan.max_eta, target, plan.allergens)):
            return "What kind of food are you in the mood for?"
        state.previous = text
        state.limits = limits
        results = await self.tool("search_restaurants", **limits, cuisine=plan.cuisine,
                                  min_spice=plan.min_spice, max_spice=plan.max_spice,
                                  min_rating=plan.min_rating, max_price=plan.max_price)
        candidates = []
        remaining = cart["total"] - (target["price"] * target["quantity"] if target else 0)
        for shop in results["restaurants"]:
            if plan.restaurant and not matches(shop["name"], plan.restaurant):
                continue
            if remaining and shop["id"] != cart.get("restaurant_id"):
                continue
            for dish in shop["dishes"]:
                if target and (target["id"] == dish["id"] or
                               ("less spicy" in text and dish["spice_level"] >= target["spice_level"])):
                    continue
                if not matches(dish["name"], plan.dish):
                    continue
                if remaining + dish["price"] * plan.quantity <= limits["budget"]:
                    candidates.append(dict(dish, restaurant=shop["name"]))
        candidates.sort(key=lambda d: (-d["rating"], d["eta_minutes"], d["price"]))
        if not candidates:
            if plan.restaurant:
                return "I couldn’t find a matching open restaurant with that name. Which restaurant did you mean?"
            return "I couldn’t find a match in your city within the current food, time and budget limits. Would you like a different dish?"
        winner = candidates[0]
        if plan.action in {"swap", "add"}:
            return await self.add(winner["id"], plan.quantity, limits, target)
        seen = set()
        for dish in candidates:
            if dish["name"] in seen:
                continue
            seen.add(dish["name"])
            state.options.append(dict(dish, limits=limits, quantity=plan.quantity))
            if len(state.options) == 3:
                break
        self.emit("options", state.options)
        return "Pick a dish to add it to your cart."

    async def add(self, dish, quantity, limits, target=None):
        edit = dict(dish_id=dish, quantity=quantity, **limits)
        if target:
            edit.update(operation="swap", replace_id=target["id"])
        await self.tool("add_to_cart", **edit)
        self.state.options = []
        return await self.preview()

    async def change(self, dish, count, limits=None):
        cart = await self.tool("add_to_cart", dish_id=dish, quantity=count, operation="set",
                               **(limits or {}))
        self.state.limits = cart["limits"]
        self.state.options = []
        return await self.preview() if cart["items"] else "Your cart is empty."


async def stream_turn(app, token, user, state, message, review):
    queue = asyncio.Queue()

    def emit(kind, data):
        queue.put_nowait({"type": kind, "data": data})

    async def run():
        try:
            async with state.lock:
                transport = httpx.ASGITransport(app=app)
                async with httpx.AsyncClient(transport=transport, headers={"Authorization": f"Bearer {token}"}) as http:
                    async with streamable_http_client("http://twiggy/mcp", http_client=http) as (read, write, _):
                        async with ClientSession(read, write) as session:
                            await session.initialize()
                            agent = Agent(user, state, emit, session)
                            try:
                                reply = await agent.turn(message, review)
                            except Refusal as exc:
                                reply = f"{exc}. Your order hasn’t been placed."
                            except HTTPException as exc:
                                reply = exc.detail
                            for word in re.findall(r"\S+\s*", reply):
                                emit("text", word)
                                await asyncio.sleep(0.018)
        except Exception as exc:
            logging.getLogger(__name__).warning("Chat interrupted (%s)", type(exc).__name__)
            emit("error", "Connection lost. Refresh to check your cart. If you approved an order, "
                 "it may already be saved. Verify its status before ordering again.")
        finally:
            queue.put_nowait(None)

    task = asyncio.create_task(run())
    try:
        while (event := await queue.get()) is not None:
            yield json.dumps(event) + "\n"
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
