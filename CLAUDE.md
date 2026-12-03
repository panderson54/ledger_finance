# Ledger — Claude Instructions

## Hosting: Render, 512 MB — design every change for it

Production runs on Render's **512 MB** instance: `uvicorn asgi:app --workers 2`, SQLite
on a persistent disk under `data/`. Measured Dec 2026 (uvicorn, 2 workers, idle): **~90 MB
per worker** plus a 25 MB supervisor (~205 MB at rest), down from ~176 MB per worker
before the MCP SDK and pandas moved to first use (Render had measured ~157 MB then, so
expect its figures to be a little lower than these). A worker that has served `/mcp`
grows to ~120 MB; the first CSV import loads pandas (+50 MB) and the first Claude call
loads anthropic (+58 MB), and previewing four statement PDFs adds ~30 MB. A worker
that has used everything still reaches ~260 MB, as before. Keep it that way:

- **Never add a third worker**, and treat any new always-loaded dependency as a cost
  to justify. Import heavy libraries (pandas, yfinance, pdfplumber, plotly, anthropic,
  mcp) inside the function that needs them, never at module level in code every
  request loads. `tests/test_mcp_http.py` checks that startup imports none of them.
- **Workers are separate processes.** Nothing kept in process memory (dicts, caches,
  job tables) is visible to the other worker, so the next request may not see it.
  Keep requests stateless, or keep shared state in the database.
- Process large inputs incrementally and drop what you don't need (e.g. pdfplumber
  `page.close()` after each page) instead of holding whole documents in memory.
- Request bodies are capped at 50 MB (`MAX_CONTENT_LENGTH` in `app/__init__.py`).
- Requests can run for minutes on Render, so do slow work (a few seconds) inline.
  Don't add background threads plus polling to dodge timeouts: that pattern was a
  Raspberry Pi workaround and caused a cross-worker bug.
- To check a change's memory, run the app as production does (uvicorn, 2 workers)
  and compare each worker's `VmHWM` in `/proc/<pid>/status` before and after.

## Architecture & Code Quality Principles

These rules apply to all new code and modifications in this codebase.

### Module Structure (after SOLID review, May 2026)

```
app/
  ai_utils.py           # Shared Claude API utilities (model constants, response parser)
  account_categories.py # Shared account category sets and allocation class list
  metrics_service.py    # Metrics recalculation and income contribution logic
  auth_service.py       # Google sign-in: allowlist matching (config-only, no DB/UI)
  access_control.py     # Deny-by-default before_request guard: every endpoint not in
                        #   PUBLIC_ENDPOINTS needs a signed-in, still-allowlisted user
  mcp_token_service.py  # Agent (MCP client) bearer tokens: config-only, hashed; read-only
                        #   unless the entry ends in :write
  mcp_server.py         # MCP tools as plain functions + create_mcp_server(flask_app, allow_writes),
                        #   which runs each call in its own (read-only unless a write tool) app context
  mcp_http.py           # One ASGI app (asgi.py): /mcp behind a bearer token, else Flask;
                        #   the MCP SDK loads on the first /mcp request, not at startup;
                        #   :write tokens reach the server that also has WRITE_TOOLS
  monthly_update_service.py # Start a month, month status, record balances + cash flow
  read_only_guard.py    # Rejects DB writes during agent requests and MCP tool calls
  settings_service.py   # AppSetting reads (get_setting, allocation targets)
  portfolio_service.py  # Read-only: latest balances, buckets, allocation overview
  income_service.py     # Passive income; fetches dividend data only when given an API key
  projections_service.py # Growth/FI projections built from stored history
  routes/               # Request handlers split by domain (sub-package)
    __init__.py         # Blueprint + sub-module imports
    helpers.py          # Shared route utilities
    dashboard.py, accounts.py, snapshots.py, spending.py,
    holdings.py, allocation.py, projections.py, income.py,
    import_export.py, settings.py, visualizations.py, auth.py,
    agent.py            # Bearer-token agent endpoints (/agent/whoami)
  brokerage_import/           # Statement/positions import (one or many files per import)
    pdf_tables.py             #   Pure layout engine: words -> lines -> header-anchored tables
    pdf_parsing.py            #   Per-institution PDF parsers (Fidelity, Schwab, Wealthfront)
    column_map.py             #   Per-institution header labels, holdings regions, cash rules
    matching.py               #   Suggest a Ledger account for each detected account
    service.py                #   Preview + commit (the only DB-writing module here)
  classification_service.py  # Ticker classification via Claude
  dividend_service.py         # Dividend data via Claude
  price_service.py            # yfinance price fetching
  import_processor.py         # CSV import engine
  dividend_calc.py            # Pure income/DRIP math
  projections.py              # Pure FI/growth projection math
  models.py                   # SQLAlchemy ORM models
  cli.py                      # `flask init-db`, `flask mcp-token <name>`
```

### SOLID & Modularity Rules

**Single Responsibility**: Each module has one job.
- Route handlers only handle HTTP: parse request → call service → return response
- Services contain business logic and external API calls; they do not handle HTTP
- Models are thin: no business logic beyond simple property accessors
- Pure math modules (`dividend_calc.py`, `projections.py`) have zero DB/Flask imports

**DRY**: Before adding code, check for an existing utility:
- Shared Claude response parsing → `app/ai_utils.parse_claude_json_response()`
- Shared model constants → `app/model constants (AI)` → `CLASSIFICATION_MODEL`, `DIVIDEND_MODEL` in `app/ai_utils`
- Account category sets → `app/account_categories.py` (`INVESTMENT_CATS`, `CASH_CATS`, `LIABILITY_CATS`, `ALLOCATION_CLASSES`, `ALL_CATEGORIES`)
- Metrics recalculation → `app/metrics_service.recalculate_metrics()`
- Income contribution logic → `app/metrics_service.compute_income_contributions()`
- Latest balance per account → `app/portfolio_service.latest_snapshots()`
- Category display buckets → `BUCKET_MAP`/`BUCKET_ORDER` in `app/account_categories.py`

**Dependency Direction**: Routes → Services → Models. Never import routes from services or models.

**Error Responses**: Always use `_bad_request(msg)` and `_not_found(resource)` helpers from `app/routes/helpers.py`. Error key is always `{'error': '...'}` (singular).

**New Services**: External API integrations belong in dedicated service modules (like `classification_service.py`). They must:
- Import API clients lazily or use `app.ai_utils.make_anthropic_client()`
- Define model name constants, never hard-code model strings inline
- Not swallow exceptions from callers — let them propagate or re-raise with context

**Authentication**: `access_control.py` denies every request from an anonymous or
no-longer-allowlisted client, so a new route is private by default. Never add to
`PUBLIC_ENDPOINTS`/`PUBLIC_STATIC_FILES` unless the login page itself needs it.
The allowlist (`LEDGER_ALLOWED_EMAILS`) is server config only; don't add a UI or
table for it. Tests use the signed-in `client` fixture; `anon_client` is signed out.

**Agent access**: AI agents authenticate with bearer tokens from `LEDGER_MCP_TOKENS`,
never a Google session. Mark an agent endpoint with `@agent_token_required` (from
`access_control.py`); the guard then requires a valid token for it (and `g.agent_name`
names the agent) instead of a session. Every agent endpoint must be **read-only** — none
may create, update or delete data. Tokens are accepted only on marked endpoints and `/mcp`, so they
can't unlock the website. Agent endpoints and MCP `TOOLS` run under `read_only_guard`,
which raises on any database write; MCP tools must also never call Claude or yfinance
and must never return institutions, account numbers, notes, addresses or the API key.
New MCP tools go in `TOOLS` in `app/mcp_server.py` and call services, like a route.
The only exception is `WRITE_TOOLS` (today just `record_monthly_update`), registered
only on the server that `:write` tokens reach. A new write tool needs the user's
explicit go-ahead, must validate all input before writing anything, and must report
what it changed.

**New Route Domains**: Add routes to the appropriate sub-module in `app/routes/`. If none fits, create a new sub-module and register it in `app/routes/__init__.py`.

**Shared Test Utilities**: Factories and mock helpers live in `tests/conftest.py`:
- `make_anthropic_mock_client(response_json)` — mock Claude API client
- `seed_ai_settings(db_session)` — seed AppSetting rows to enable AI features
- `make_investment_account(db_session)` — brokerage account factory
- `make_holding(db_session, account_id)` — holding factory

### What NOT to Do
- Do not add business logic to route handlers — extract to a service
- Do not duplicate category sets — import from `app/account_categories.py`
- Do not hard-code Claude model names — use constants from `app/ai_utils.py`
- Do not add new module-level mutable globals — use class instances or app config
- Do not silently swallow exceptions in service error paths — callers should decide

---

## Pre-Commit Clean Code Pass

Before creating any commit, run a clean code pass over all changed files. Check each of the following:

### SOLID & DRY
- Does any new function duplicate logic that already exists elsewhere? Search for helpers in `app/routes/helpers.py`, `app/ai_utils.py`, `app/account_categories.py`, and adjacent service modules before writing new code.
- Does any new service function share boilerplate with an existing one? Extract a private helper (e.g., `_call_claude(messages, api_key)` in a service) rather than copying the structure.
- Does any route handler contain business logic that belongs in a service?

### Readability & Comments
- Remove any docstring or comment that describes WHAT the code does — well-named identifiers do that already.
- Keep only comments that explain a non-obvious WHY: a hidden constraint, a subtle invariant, a workaround, or a surprising omission (e.g., "does not persist — frontend confirms before saving").
- Prefer one-liner docstrings over multi-line blocks. No multi-paragraph docstrings.

### Code Duplication in JS/Frontend
- Any two JS functions that differ only by a field name or string constant should be unified into a single function with a parameter.
- State management functions (e.g., `setLoading`, `resetModal`) should only control the elements they own — do not reach into other components' state from inside them.

### Logging
- Every service call that hits an external API (Claude, yfinance) should log at `INFO` level with structured fields: what was called, what account/resource it applies to, and what was returned (count, result summary).
- Every caught exception that returns a 4xx/5xx should log at `WARNING` level with `%s` formatting (not f-strings), so the message is only formatted if the log level is active.

### Test Coverage
- Every new public function in a service module needs at least: success case, empty/no-op case, invalid input case, and API/external failure case.
- Every new route needs at least: resource not found (404), missing auth/config (503), invalid input (400), and success (200).
- Do not add tests that exercise the same code path twice under different names.

### Run the test suite
```bash
# Windows
.\venv\Scripts\python -m pytest tests/ -q

# Mac/Linux
python -m pytest tests/ -q
```
All tests must pass before committing.

---

## Database Migrations

**Before running any `flask db upgrade` or `flask db migrate`, always back up the database first:**

```bash
# Activate venv first (source venv/bin/activate  or  venv\Scripts\activate on Windows)
python scripts/backup_db.py
```

This copies `data/finance.db` to `data/archive/finance_<timestamp>.db`. The archive directory is gitignored along with the rest of `data/`.

Then proceed with the migration:

```bash
flask db upgrade
```
