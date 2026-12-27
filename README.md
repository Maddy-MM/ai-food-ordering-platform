# Twiggy Genie

Twiggy Genie supports simulated food ordering from a web chat or an external MCP assistant. It uses the same eight authenticated tools for both paths.

[Open Genie](https://twiggy-genie-s1se.onrender.com/) · [API reference](https://twiggy-genie-s1se.onrender.com/docs)

For hosted testing, use `https://twiggy-genie-s1se.onrender.com` as the base URL in the token example below. Send the resulting bearer token to `https://twiggy-genie-s1se.onrender.com/mcp` using Streamable HTTP. Allow about a minute for the first request after inactivity.

## Run locally

From the project root in PowerShell with Python 3.13 and uv installed, run the following. The first seed downloads the organizer's dataset. SQLite is the local default. To use PostgreSQL, set DATABASE_URL with the postgresql+psycopg driver before seeding and starting the server.

```powershell
uv venv
uv pip sync requirements.txt
.venv/Scripts/python seed.py
.venv/Scripts/python -m uvicorn main:app
```

Open [Genie](http://127.0.0.1:8000/) or the [API reference](http://127.0.0.1:8000/docs). MCP clients use **Streamable HTTP** at `http://127.0.0.1:8000/mcp`.

## Configure Genie

Copy [the example environment file](.env.example) to `.env` if you want to configure the model. Keep a blank key to use the local fallback.

Set `OPENAI_API_KEY` in a private project-root `.env` or server environment and restart Uvicorn. The production default is `gpt-6-luna`. Set `OPENAI_MODEL` to override it. Genie sends the current request, previous request and cart item names to the API. The [OpenAI function calling guide](https://developers.openai.com/api/docs/guides/function-calling) describes this structured step. A limited local parser handles missing credentials or failed model calls, with the fallback visible in the trace.

Choose **Something spicy**, add a dish, then type “make it two.” Check the total and respond to the latest review. If the total exceeds your limit, review the unchanged cart. Only approve a simulated order when ready. Try tracking and cancellation within the first minute.

Use a single worker for this prototype. Chat context is held in server memory while the database stores orders and carts. Model-backed public hosting needs appropriate usage controls before sharing the provider account.

## Test access

On the public homepage, start as a guest to try Genie immediately. To test sign-in and saved carts, use **Create account** with a unique test username and password, then sign out and sign back in with the same credentials. Create a new guest token using the endpoint below for automated API and MCP testing.

## Feature status

| Feature | Status |
| --- | --- |
| Search and recommendations with diet, allergen, budget and ETA constraints | Implemented and tested |
| Account creation, sign-in and carts | Implemented and tested |
| Eight authenticated MCP ordering tools | Verified with MCP Inspector and the Python SDK |
| Explicit checkout approval, tracking and cancellation | Tested with simulated orders |
| Saved conversations across refreshes | Planned |

## AI usage log

| Where AI was used | What it helped with | Verification |
| --- | --- | --- |
| Development | OpenAI Codex assisted with implementation, tests, UI, and documentation. | Automated tests, MCP client checks, and hosted smoke tests are described below. |
| Runtime | GPT-6 Luna turns natural-language requests into structured intents. | The live evaluation below records model usage and checks the resulting recommendations and orders. Backend rules enforce constraints and approvals. |

## Obtain a test token

Send `POST /api/eval/token` with a JSON profile. This creates a **new account on every request** and returns `{"token":"..."}`. Accepted diets are `veg`, `jain`, `eggetarian` and `nonveg`. Supply a supported city, an allergen list and a whole-rupee budget. In a second PowerShell terminal run

```powershell
$base = 'http://127.0.0.1:8000'
$profile = '{"diet":"veg","allergens":["peanut"],"city":"Bengaluru","budget":500}'
$session = Invoke-RestMethod -Method Post -Uri "$base/api/eval/token" -ContentType 'application/json' -Body $profile
$headers = @{Authorization = "Bearer $($session.token)"}
Invoke-RestMethod -Uri "$base/api/me" -Headers $headers
```

Use the returned token as `Authorization: Bearer <token>` on every MCP request, including initialization. Keep the same token throughout a scenario. It expires after 24 hours. Keep credentials out of screenshots and Git.

## Test with MCP Inspector

With Node.js installed, install the tested Inspector version into a local ignored directory. The test starts a temporary server and database, obtains a fresh credential and verifies discovery and all eight operations using the official Inspector CLI.

```powershell
npm.cmd install --prefix .inspector --ignore-scripts --no-audit --no-fund @modelcontextprotocol/inspector@2.13.0
.venv/Scripts/python -m pytest test_inspector.py -qs
.venv/Scripts/python -m pytest -q
```

Without the local Inspector install, pytest skips that one exercise. The Python SDK tests still start a real HTTP server. For manual use, launch `.inspector/node_modules/.bin/mcp-inspector.cmd`, select Streamable HTTP, enter the MCP URL and set the Authorization header using the token above. Connect and list tools.

| Tool | Example arguments |
| --- | --- |
| `search_restaurants` | `{"cuisine":"South Indian","veg":true,"max_price":350}` |
| `get_menu` | `{"restaurant_id":"R001"}` |
| `add_to_cart` | `{"dish_id":"D0001","quantity":1}` |
| `view_cart` | `{}` |
| `preview_order` | `{}` |
| `place_order` | `{"confirmation_id":"<from preview>"}` after the user says yes |
| `track_order` | `{"order_id":"<from placement>"}` |
| `cancel_order` | `{"order_id":"<from placement>"}` before preparation |

Search filters are read-only. Pass any tighter diet, allergens, budget and max_eta again with the cart edit. Use operation `set` for absolute quantities, zero to remove, or `swap` with replace_id. A cart uses one shop. Changes invalidate previews.

Only the latest five-minute preview is valid. Above ₹2,000 the first approval returns `AWAITING_SECOND_CONFIRMATION`. Ask again and submit the replacement confirmation ID only after a second yes. Only `PLACED` signifies a completed purchase. The simulated order advances every 30 seconds, with cancellation allowed during the first 60 seconds.

See [architecture](ARCHITECTURE.md) and the [MCP integration tests](test_mcp.py) for implementation details and test coverage.

## Live evaluation

Run from the project root with the server environment or private .env configured. The script uses a fresh temporary SQLite database, the FastAPI test client, real Genie and MCP handlers and live API requests. It requires no running server. A rerun uses billable model tokens and replaces the report unless you pass a different output path.

```powershell
.venv/Scripts/python evaluate.py --output eval-results.json
.venv/Scripts/python evaluate.py --ids 1 2 5 6 13 --output eval-subset.json
```

**December 25, 2026 · GPT-6 Luna · all supplied IDs 1–40**

| Metric | Final run |
| --- | ---: |
| Task success | 35/40 (87.5%) |
| Detected constraint violations | 0 |
| Average MCP calls per case | 4.4 |
| Mean elapsed time per case | 2.377 s |
| Estimated model cost for the run | US$0.0034186 |

[Detailed results](eval-results.json) include calls, elapsed time, model usage, approvals, outcome and failure reason. The 40 cases cover 13 prompt texts. Case 4 used a deterministic clarification. The other 39 used OpenAI. The runner defaults missing budgets to ₹500 and preserves supplied budgets. It chooses the first suggestion, answers yes only after each preview and checks actual orders, cart events and recommendations against the supplied catalogue and constraints. Timing includes all simulated conversation turns and streamed replies, excluding account setup, scoring and public hosting.

Cost uses reported tokens at [standard short-context prices](https://developers.openai.com/api/docs/models/gpt-6-luna) per million tokens. Input $0.10, cached input $0.01, cache writes $0.125 and output $0.50. Excludes other runs, hosting and taxes. Model outputs and latency vary.

Five cases remained incomplete. Case 5 requested a high-value test with a ₹400 cap. Cases 15 and 29 had no eligible chicken biryani for two. Cases 20 and 34 had no qualifying dessert below ₹150. All five returned no match. A separate live Mumbai run with a ₹5,000 budget verified both approvals for a ₹2,860 order. The initial 40-case pass scored 34/40. Tightening category handling restored case 13 on the rerun.

## Hosting

[Render blueprint](render.yaml) targets a free web service in Singapore. The live app uses Neon Free PostgreSQL in Singapore. Set `DATABASE_URL` privately with the `postgresql+psycopg://` driver and TLS enabled, and set `OPENAI_API_KEY` as a separate secret. The start command seeds the database and launches a single worker. Render web services can sleep after 15 minutes of inactivity. Neon compute wakes on demand within its Free plan quotas. [Render limits](https://render.com/docs/free) · [Neon limits](https://neon.com/docs/introduction/plans)

The deployment check passed over public HTTPS for all 14 API operations and eight MCP tools, including two simulated orders that were tracked and cancelled. The 40-case live model evaluation ran locally. See [architecture](ARCHITECTURE.md) for storage, approval and concurrency decisions.
