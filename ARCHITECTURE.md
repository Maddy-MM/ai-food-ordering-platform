# Twiggy Genie architecture

A single FastAPI application serves the Jinja2 page, account and commerce routes, streaming chat and the authenticated Streamable HTTP MCP endpoint. The local default uses SQLite. The Render service connects to Neon PostgreSQL in Singapore over TLS through SQLAlchemy Core and psycopg.

```text
Browser -> /api/chat -> Genie -> in-process HTTP client -> /mcp
                          |                                 ^
                          +-> OpenAI interpret              |
External assistant or Inspector ----------------------------+
                                                            |
REST commerce routes ---------------------> commerce.py <---+
                                                 |
                                         SQLAlchemy -> database
```

## Request boundaries

- [main.py](main.py) validates profiles and creates accounts. Each evaluation request creates a separate user and session. Signup hashes passwords with Argon2. The database stores token digests and a 24-hour expiry. A bearer credential resolves the caller on every request.
- [intent.py](intent.py) sends the message, previous request and cart dish names to the OpenAI Responses API. The model proposes a structured intent through a function. It receives neither the bearer credential nor the server's purchase confirmation. A smaller local parser handles common expressions and supplies fallback behavior.
- [genie.py](genie.py) reads the current cart, narrows the search, asks for clarification, or invokes a specific tool. It sends requests through the Python MCP SDK using an in-process HTTP transport with the user's credential. The browser receives newline-delimited activity, cart, suggestion, preview and text events.
- [twiggy_mcp.py](twiggy_mcp.py) defines all eight tool schemas. The stateless HTTP manager handles discovery and dispatch. Authenticated identity belongs to the individual request. Synchronous database work runs in worker threads.
- [commerce.py](commerce.py) applies the same rules for REST and MCP. It filters actual dishes, omits untrusted restaurant descriptions, checks dietary and allergen labels, and keeps tighter limits on cart edits. Distance to the supplied coordinates or city reference point determines travel time at 25 km/h. The slowest preparation time sets the kitchen estimate.
- [db.py](db.py) defines restaurants, dishes, users, sessions, locations, carts and orders. [seed.py](seed.py) checks the archive fingerprint and refreshes catalogue rows by their original IDs. Receipts preserve historical prices.

## Data model

| Data | Relationships and purpose |
| --- | --- |
| Restaurants and dishes | Each restaurant has many dishes. Dishes carry price, dietary labels, allergens and prep time. |
| Users, locations and sessions | A user owns saved locations and sessions. Each session stores a token digest and expiry. |
| Carts and orders | Each user has at most one active cart and can have multiple orders. An order receipt captures the price and items at purchase time. |

## Trade-offs

- SQLite keeps local setup simple. Hosted PostgreSQL preserves accounts, carts and orders across deploys and allows row-level checkout locks.
- A single worker keeps the current dialogue in memory without a separate service. A restart clears that dialogue while database records persist.
- Straight-line ETA keeps the demo independent of mapping services. It estimates travel time without route or traffic data.

## Approval and concurrency

The browser receives a random review reference tied to the latest server-side preview. An explicit affirmative reply must return that reference. An intervening turn clears it. External clients are responsible for asking their own users before invoking placement.

The database keeps one five-minute preview per cart. Checkout locks the user row on PostgreSQL or starts an immediate write transaction on SQLite, then recomputes the receipt. The owner, version, total, items, address, limits and availability have to agree. Above ₹2,000 the first confirmation rotates the ID and asks for a second approval. A successful purchase inserts the order and deletes the cart in one transaction. A concurrent retry sees an empty cart.

Tracking derives status from the placement timestamp in 30-second intervals. Cancellation is allowed before preparation and overrides later status changes. The prototype simulates delivery.

## Operating limits

Use one Uvicorn worker. Current conversational state lives in a bounded in-memory store keyed by token digest. Restarts lose pending dialogue and the last order shortcut. PostgreSQL retains the cart and order records. A larger deployment would need shared conversation storage, migration tooling, model spending controls and per-user quotas. Free hosting may sleep while idle.

## Verification

[The evaluation runner](evaluate.py) sends sample requests to the chat endpoint in a temporary SQLite database. It captures MCP calls, checks emitted items against source data, and inspects persisted receipts. The [README](README.md) reports measured results and scoring assumptions.
