# Ledger

[![CI](https://github.com/your-username/ledger/actions/workflows/ci.yml/badge.svg)](https://github.com/your-username/ledger/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.10+](https://img.shields.io/badge/python-3.10%2B-blue.svg)](https://www.python.org/)

A self-hosted personal finance dashboard for tracking net worth, savings rate, and asset distribution. Built for fast monthly data entry (<5 min/month) with flexible visualizations.

> **Security Notice**
>
> Every page and API requires Google sign-in, and only addresses listed in `LEDGER_ALLOWED_EMAILS` get in (see [Google Sign-In](#google-sign-in)). Keep that list short, serve the app over HTTPS, and keep `SECRET_KEY` secret: anyone holding it can forge a session.

---

## Features

- **Net worth tracking** across assets and liabilities with automatic monthly metrics calculation
- **Monthly data entry** with per-account balance snapshots and inline editing
- **Spending tracking** by account/card (income and expenses) with auto-calculated savings rate
- **Projections / Path to FI** — compound-growth forecast to a target net worth with configurable contribution and return rate assumptions
- **Asset allocation & drift report** — target vs. actual allocation across asset classes with rebalancing guidance
- **Holdings tracking** — record individual stock/fund positions per account for allocation drill-down
- **CSV import** for historical data with flexible month header parsing (`Jan '24`, `Jan 2024`, `2024-01`, etc.)
- **CSV export** — download all monthly snapshots and spending data as a spreadsheet
- **Full database export/import** — Settings → Database Backup & Migration downloads every table as JSON; importing that file on another instance (after `flask init-db`) replaces all of its data; `python scripts/export_db.py` writes the same file from the command line on the host, no sign-in needed
- **S&P 500 benchmark comparison** — overlay index returns on your net worth chart to see how you track against the market
- **Account history charts** — per-account balance history via Plotly with dark-mode support
- **Recurring entries** — mark spending entries as recurring so they pre-populate in new months
- **Onboarding wizard** — guided first-run setup flow to create accounts and seed initial balances
- **Import audit log** tracking all CSV import history

---

## Screenshots

![Financial Dashboard](docs/hero.png)

![Financial Dashboard (dark mode)](docs/hero_dark.png)

![Monthly Data Entry](docs/monthly_update.png)

![Reports — Portfolio Allocation & Asset Drift](docs/charts.png)

![Projections — Path to FI](docs/projections.png)

To see the app populated with realistic demo data (~$120k–$212k net worth trajectory over 24 months), run the seed script after setup:

```bash
python scripts/seed_demo.py
```

---

## Tech Stack

- **Backend:** Python 3, Flask 3.0, SQLAlchemy 2.0, Flask-Migrate
- **Database:** SQLite (local, zero-config)
- **Frontend:** Bootstrap 5, Plotly 5.18, vanilla JS
- **Data processing:** pandas 2.2

---

## Quick Start (Local Development)

### Prerequisites

- Python 3.10+
- Git

### Installation

```bash
git clone https://github.com/your-username/ledger.git
cd ledger
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
pip install -r requirements.txt
```

### Configure environment

Generate a secret key:

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

Create a `.env` file in the project root (or copy `.env.example`):

```
SECRET_KEY=<paste-generated-key-here>
DATABASE_URL=sqlite:///data/finance.db
FLASK_ENV=development
GOOGLE_CLIENT_ID=<from Google Cloud Console>
GOOGLE_CLIENT_SECRET=<from Google Cloud Console>
LEDGER_ALLOWED_EMAILS=you@gmail.com
```

See [Google Sign-In](#google-sign-in) for creating the OAuth client. Without
these values the app still starts in development, but nobody can sign in.

### Initialize the database

```bash
flask init-db
```

`flask init-db` creates the schema on a new, empty database and applies any
pending migrations to an existing one (the Docker image runs it on every start).
Plain `flask db upgrade` only works on a database that already exists.

### Run the app

```bash
python run.py
```

App runs at **http://localhost:5001** and creates `data/finance.db` on first launch.

> **For always-on deployment**, see the [Docker](#docker-quickest-setup) and [Render](#render-hosted-instance) sections below. `python run.py` is for local development only.

---

## CSV Import Format

Go to `/import` and upload a CSV in this format:

```
Category,Jan '24,Feb '24,...
Cash,"$25,000","$26,500",...
Retirement,"$150,000","$152,000",...
Investments,"$75,000","$76,000",...
Real Estate,"$400,000","$400,000",...
Mortgage,"$300,000","$299,000",...
Income,"$8,000","$8,000",...
Expenses,"$5,500","$5,200",...
```

Accepted month header formats: `Jan '24`, `Jan 2024`, `January 2024`, `2024-01`, `01/2024`

CSV import is idempotent — re-importing the same data upserts without duplicating.

---

## Project Structure

```
ledger/
├── app/
│   ├── __init__.py           # Flask app factory
│   ├── models.py             # SQLAlchemy models
│   ├── routes/               # Page routes + REST API, split by domain
│   ├── mcp_server.py         # Read-only MCP tools for AI agents
│   ├── mcp_http.py           # One ASGI app: /mcp (bearer token) + the Flask site
│   ├── import_processor.py   # CSV parsing and import logic
│   ├── templates/            # Jinja2 HTML templates
│   └── static/               # CSS and JS assets
├── data/                     # SQLite DB lives here (gitignored)
├── logs/                     # App logs (gitignored)
├── migrations/               # Flask-Migrate migrations
├── scripts/                  # Utility scripts
├── tests/                    # Test suite
├── .env                      # Environment variables (gitignored)
├── requirements.txt
├── run.py                    # Development entry point (port 5001)
└── asgi.py                   # Production entry point: site + /mcp (uvicorn)
```

---

## Database Schema

| Table | Purpose |
|---|---|
| `accounts` | Financial accounts (Cash, Retirement, Investments, Real Estate, Mortgage) |
| `account_snapshots` | Monthly balance per account — one row per account per month |
| `spending_entries` | Income and expenses tracked by card/account name |
| `asset_allocations` | Asset class distribution per investment account |
| `calculated_metrics` | Pre-computed monthly totals (net worth, save rate, monthly change) |
| `app_settings` | Key/value config store (e.g. target allocation percentages) |
| `import_logs` | Audit trail for CSV imports |

Metrics are automatically recalculated whenever a snapshot or spending entry is written. All currency values use `Numeric(12,2)` to avoid floating point errors. Dates are stored as the first day of the month.

---

## Deployment

### Google Sign-In

Every page requires signing in with a Google account listed in
`LEDGER_ALLOWED_EMAILS`. That environment variable is the **only** place access
is granted — there is no sign-up, user table, or admin UI. Matching is
case-insensitive and ignores the dots Gmail ignores. The allowlist is re-checked
on every request, so removing an address and restarting the app signs that
person out immediately.

1. In [Google Cloud Console](https://console.cloud.google.com/apis/credentials),
   configure the OAuth consent screen (External, Testing is fine; add your
   accounts as test users), then **Create credentials → OAuth client ID →
   Web application**.
2. Under **Authorized redirect URIs** add your callback URL exactly, e.g.
   `https://ledger.example.com/auth/google/callback` (and
   `http://localhost:5001/auth/google/callback` for local development).
3. Set `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REDIRECT_URI` (the
   same callback URL) and `LEDGER_ALLOWED_EMAILS` (comma-separated) in `.env`,
   then restart.

In production (`FLASK_ENV=production`) the app refuses to start unless all four
are set. Session cookies are `Secure`, so production must be served over HTTPS.

> **Google only accepts `https://` redirect URIs on a real domain name** (plain
> `http://` is allowed only for `localhost`). A server reached as `http://<ip>`
> cannot complete Google sign-in — serve it from a domain with HTTPS first
> (Render does this for you).

### MCP Server (AI Agent Access)

`app/mcp_server.py` defines a **read-only** [MCP](https://modelcontextprotocol.io)
server so an AI agent can answer questions about your finances. It exposes:

| Tool | What it returns |
|---|---|
| `get_financial_snapshot` | Net worth (total, excluding real estate, liquid), balances by bucket, YTD save rate vs target |
| `get_net_worth_history` | Monthly net worth series and CAGR (optional `start_month`/`end_month`, `YYYY-MM`) |
| `get_cash_flow` | Monthly income, expenses, save rate and entries by source; recurring templates |
| `list_accounts` / `get_account_history` | Accounts with latest balances; one account's monthly balances |
| `get_holdings` | Holdings with value, weight, asset-class split, concentration |
| `get_asset_allocation` | Actual vs target allocation, drift, rebalance amounts, market-cap mix |
| `get_passive_income` | Dividend income (cached data only), after-tax estimate, rental income |
| `project_net_worth`, `project_financial_independence`, `project_dividend_income` | Growth, FI and DRIP projections (computed, never saved) |
| `get_month_status` | One month's update: each account's balance vs its previous one, missing balances, cash flow, pending recurring entries |
| `record_monthly_update` | **Write tokens only.** Records a month's account balances and income/expense totals per source |

Every tool except `record_monthly_update` is read-only: each call runs under
`read_only_guard`, which rejects any database write, and none refreshes prices or
fetches dividend data (stale data comes back with a warning instead). Institutions,
account numbers, notes, addresses and the API key are never returned.

`record_monthly_update` does what the Monthly Update page does: it starts the month
(adding any active recurring entries it lacks), upserts the balances and one total per
income/expense source, and recalculates net worth and save rate. Existing values are
overwritten, and the response lists every item with its previous and new amount. Input
is validated as a whole before anything is written, future months are rejected, and
`dry_run: true` previews the changes without saving. Only tokens configured with
`:write` see this tool; for every other token it doesn't exist.

Run it locally over stdio (e.g. for Claude Desktop):

```bash
python -m app.mcp_server
```

or reach it remotely at `https://<your-domain>/mcp` (streamable HTTP, stateless, JSON
responses). Every remote request needs `Authorization: Bearer <token>`; tokens unlock
only the MCP tools and agent endpoints, never the website, which still requires Google
sign-in.

Tokens are configured only in server env, like the email allowlist — there's no table or
UI for them, and only a hash of each token is stored:

1. `flask mcp-token muse` prints a new token (give it to the agent; it isn't
   stored anywhere) and a `muse:<sha256>` entry. Add `--write` to let the agent
   record monthly updates — its entry then ends in `:write`.
2. Add the entry to `LEDGER_MCP_TOKENS` (comma-separate one per agent) and
   restart. A malformed entry stops startup rather than being ignored. To make an
   existing token read-only (or writable), remove (or add) `:write` and restart.
3. To revoke, remove the entry and restart. Each request is logged with the
   agent's name (`MCP request from muse`); rejected tokens log a warning.

To check a token works:

```bash
curl -H "Authorization: Bearer ldmcp_..." https://ledger.andersonmckinley.com/agent/whoami
# {"agent": "muse"}
```

A missing, wrong or revoked token gets `401 {"error": "invalid_token"}`.

The remote endpoint needs the ASGI server: run `uvicorn asgi:app` (the Docker
`entrypoint.sh` does). A WSGI server such as `gunicorn run:app` serves the site
but not `/mcp`. Clients that only support OAuth-based MCP auth (not a static bearer
token) can't connect.

### Security Before You Deploy

- Only accounts in `LEDGER_ALLOWED_EMAILS` can reach any page or API; everything
  else redirects to the sign-in page (or gets `401` for non-GET requests)
- Serve the app over HTTPS whenever it's reachable beyond `localhost`

---

### Docker (Quickest Setup)

The fastest way to run Ledger on any machine with Docker installed.

**1. Generate a secret key:**

```bash
python3 -c "import secrets; print(secrets.token_hex(32))"
```

**2. Create a `.env` file** (or copy `.env.example`):

```
SECRET_KEY=<paste-generated-key-here>
DATABASE_URL=sqlite:////app/data/finance.db
FLASK_ENV=production
GOOGLE_CLIENT_ID=<from Google Cloud Console>
GOOGLE_CLIENT_SECRET=<from Google Cloud Console>
GOOGLE_REDIRECT_URI=http://localhost:5001/auth/google/callback
LEDGER_ALLOWED_EMAILS=you@gmail.com
```

**3. Start the container:**

```bash
docker compose up -d
```

Open **http://localhost:5001** in your browser. Data is persisted in `./data/finance.db` on your host machine. To stop: `docker compose down`.

To update after a code change: `docker compose build && docker compose up -d`.

---

### Render (Hosted Instance)

The live instance runs on Render's **512 MB** instance type. Whatever the service's
start command, it must:

- run `uvicorn asgi:app` (the `/mcp` endpoint needs the ASGI app), with **at most 2 workers**
- keep `data/` on a persistent disk: the SQLite database lives there, and the rest
  of the filesystem is wiped on every deploy
- set the environment variables listed in `docker-compose.yml`

**Memory budget** (measured Dec 2026, uvicorn with 2 workers): about 90 MB per idle
worker plus a 25 MB supervisor, so ~205 MB at rest (it was ~176 MB per worker before
the MCP SDK and pandas moved to first use; Render then measured ~157 MB, so its figures
run a little lower than these). Heavy libraries load only when a feature first needs
them, and then stay loaded in that worker: the MCP SDK on the first `/mcp` request
(+30 MB), pandas on the first CSV import (+50 MB), the Anthropic SDK on the first
Claude call (+58 MB), plus ~30 MB to preview four statement PDFs at once. A worker
that has done all of that ends up around 260 MB, about where it would have been
before, so a third worker still would not fit. Each request body is capped at 50 MB
(`MAX_CONTENT_LENGTH`).

---

## Database Migrations

When models change:

```bash
flask db migrate -m "description"
flask db upgrade
```

---

## API Reference

| Method | Endpoint | Description |
|---|---|---|
| GET | `/api/networth-history` | Net worth time series |
| GET | `/api/account-balances/<id>` | Balance history for one account |
| GET | `/api/months` | List of all months with summary metrics |
| POST | `/api/months` | Create a new month |
| DELETE | `/api/months/<YYYY-MM>` | Delete all data for a month |
| POST | `/api/snapshots` | Create or update an account snapshot |
| PUT | `/api/snapshots/<id>` | Update snapshot balance |
| DELETE | `/api/snapshots/<id>` | Delete a snapshot |

---

## Development Notes

- Port is **5001** (not 5000) — changed to avoid conflict with macOS AirPlay
- Uses Flask application factory pattern (`create_app()`)
- CSV import is idempotent — re-importing the same data upserts without duplicating
- `.csv` files and `data/finance.db` are gitignored
- Run tests with `pip install -r requirements-dev.txt && pytest`

### AI Classification (Optional)

The Holdings feature can use the Claude API to auto-classify tickers into asset classes. To enable it, add your Anthropic API key in Settings. **The key is stored in plaintext in `data/finance.db`** — rotate it at [console.anthropic.com](https://console.anthropic.com/settings/keys) if your data directory is ever accessed by an unauthorized party. Each new ticker lookup costs ~$0.001–$0.01; results are cached so the same ticker is only classified once.

---

## License

MIT
