# Cursor notes — Sinegu Main (stratIntegrated)

## PHP API (WAMP)

- Bot and workers talk to PHP under **`API_BASE_URL`** in **`src/config.py`** (default local: **http://localhost/sinegu-api**).
- On Windows, open a shell and run:

  `cd C:\wamp64\www\sinegu-api`

- That tree is the PHP API (`flask/*.php`) used by **`src.main`**, **`src.accounts_listener`**, and the fetch scripts.
- Bot startup loads config from: **`{API_BASE_URL}/flask/fetch_bot_config.php`** — it must return **valid JSON** (not HTML or PHP warnings).

### Insert position row (`insert_position.php`)

Flask and **`src/fetch_active_positions.py`** persist each open leg with:

- **URL:** **`POST {API_BASE_URL}/flask/insert_position.php`**
- **Body (JSON):**

| Field | Required | Description |
|--------|----------|-------------|
| **`account_id`** | Yes | Internal account id (matches `accounts` / `fetch_accounts.php`). |
| **`ticker`** | Yes | Normalized symbol (e.g. epic without hyphen). |
| **`price`** | No | Entry / level from market order fill (`resolve_market_order_fill`). |
| **`unrealized_pnl`** | No | From Capital.com `position.upl` at open. |
| **`deal_id`** | No | Permanent Capital.com **deal id** → `positions.deal_id`. Used for targeted delete on close and idempotency. |
| **`side`** | No | **`BUY`** or **`SELL`** — direction of the opening order. Always set by `trading_handler`. |
| **`strategy`** | No | Strategy label from the TradingView webhook JSON (e.g. `"trend_momentum"`). |

PHP should bind **`deal_id`** into the **`positions`** table when present. The bot resolves ids from **GET `/api/v1/positions`** (`position.dealId`, `affectedDeals`, or **GET `/api/v1/confirms/{dealReference}`** when only an `o_…` reference exists); see **`src/capital_api.py`** (`resolve_open_position_deal_id`).

### Bulk position sync (`sync_positions.php`)

Incremental sync (no per-account **DELETE all** before insert):

- **URL:** **`POST {API_BASE_URL}/flask/sync_positions.php`**
- **Body:** `{"account_id": <int>, "positions": [ {"ticker", "deal_id", "price", "unrealized_pnl}, ... ]}`
- **Empty `positions`:** deletes all rows for that `account_id` (explicit wipe — Flask normally does not send this when Capital returns 0 rows, to avoid clearing on API glitches).
- **Non-empty:** deletes rows whose **`deal_id`** is not in the snapshot (closed on broker); upserts each leg (**UPDATE** by `account_id`+`deal_id`, else **INSERT**); handles **`deal_id`** null legs per ticker as documented in the PHP file header.

Flask uses **`src/position_sync.py`** (`positions_by_asset_to_sync_rows`) and **`db_replace_positions`** in **`src/main.py`** (same name, new behaviour). **`src/fetch_active_positions.py`** calls the same endpoint.

### Delete position (`delete_position.php`)

- **`POST`** with **`{"account_id", "deal_id"}`** — deletes the single row matching that Capital.com deal id (used right after a successful close).
- **`POST`** with **`{"account_id", "ticker"}`** — deletes all rows for that account and symbol (full exit cleanup).

### Completed trade (`insert_trade.php`)

Optional JSON **`side`**: **`LONG`** / **`SHORT`** (which side was closed) on exit rows.

### Trading log (`insert_trading_transaction.php`)

Optional JSON on entry/exit: **`side`** (e.g. **`BUY`** / **`SELL`** on entry, **`LONG`** / **`SHORT`** on exit), **`deal_id`**, **`unrealized_pnl`**, **`strategy`**. Ensure MySQL **`capital_trades_transactions`** has these columns if you use them (add via phpMyAdmin if inserts fail).

---

## TradingView → Flask webhook (`POST /webhook`)

The Flask app in **`src/main.py`** receives **JSON** from TradingView alerts. Use a body like this (placeholders expand when the alert fires):

```json
{
  "secret": "sinegual_test1",
  "strategy": "trend_momentum",
  "action": "{{strategy.order.comment}}",
  "symbol": "{{ticker}}"
}
```

| Field | Role |
|--------|------|
| **`secret`** | Must match **`webhook_secret`** from bot config (DB / `fetch_bot_config.php`). Wrong secret → `403`. |
| **`strategy`** | Optional label for your alert (e.g. strategy name). Used when persisting exit-related data; if omitted on exits, defaults are applied in code. |
| **`action`** | Trading instruction after normalization (e.g. `BUY`, `SELL`, `EXIT_LONG`, `EXIT_SHORT`, `EXIT`). TradingView often maps this from **`{{strategy.order.comment}}`** or a fixed string. |
| **`symbol`** | Ticker / epic key (also accepts **`ticker`** as an alias in the parser). |

**Optional fields** the handler may use: `price`, `close`, `type` (e.g. `demo` to target demo accounts only).

Point TradingView’s webhook URL at your running bot, e.g. **`http://<host>:5000/webhook`** (port from your deployment; default Flask bind is **5000** in `src/main.py`).

---

## Webhook queue, pacing, and 429 handling

### How it works

All incoming TradingView signals are placed in a single in-process `queue.Queue` and processed one at a time by a dedicated daemon thread (`_webhook_worker`). This replaces the old approach of spawning a new thread per alert, which could flood the Capital.com API during burst windows.

```
TradingView -> POST /webhook -> _webhook_queue (bounded) -> one worker thread -> Capital.com
```

### Backlog math

With **300 enabled accounts** and a `WEBHOOK_INTER_ACCOUNT_DELAY` of 1 second, one signal takes roughly **300 seconds** (~5 min) of Capital-facing work. If **5 signals queue up** simultaneously, the last one may not execute for **~25 minutes**. This is intentional: the project policy is **"slower is acceptable, missing a trade is not"**.

### Back-pressure (503)

If the queue is already at `WEBHOOK_QUEUE_MAXSIZE` (default **200**) jobs, `/webhook` returns **`503 Server busy`**. TradingView will log the failure; you can inspect it to see if the queue is ever overwhelmed. In practice, the queue should never fill given typical daily volumes (20-40 trades).

### 429 retry policy (inside the worker)

Replaces the older quick-retry / long-sleep flow. Now a rate-limited job is **immediately** sent to the back of the queue with a cooldown timestamp so the worker can keep serving unrelated alerts.

| Scenario | Behaviour |
|----------|-----------|
| Rate-limited, **0 accounts executed** | **No quick retries.** Stamp `ready_at = now + WEBHOOK_RATE_LIMIT_COOLDOWN_SEC` (default **60s**), tail-requeue. Worker moves on. When the cooled job reaches the front, it sleeps the remainder of the cooldown then runs once. Up to **`WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES`** (default **2**) requeues, then dropped with a CRITICAL log + a `rate_limited_dropped` row. |
| Rate-limited, **>=1 account already executed** | Not replayed (would duplicate placed orders). CRITICAL log + a `rate_limited_partial` row. |

**Episode throttle.** Each "episode" (a job entering rate-limit) writes exactly **one** `capital_api_logs` row and triggers **one** email to the admin recipients, on the first requeue. Subsequent cooldown requeues of the same job are silent. A final `rate_limited_dropped` row (no email) is written when the cap is reached.

### Capital.com API events (`log_capital_api_event.php`)

- **URL:** `POST {API_BASE_URL}/flask/log_capital_api_event.php`
- **Auth:** JSON `secret` must equal `$CAPITAL_API_LOG_SECRET` in `flask/config_bot_listener.php` (matches `CAPITAL_API_LOG_SECRET` in `src/config.py`).
- **Body (JSON):** `event_type` (required), optional `account_id`, `account_name`, `ticker`, `action`, `http_status`, `source`, `message`, `send_email` (default `true`).
- **Effect:** appends a row to `capital_api_logs`; if `send_email` is true, emails three admins via `smtp.php` (`sendEmail`). Email failures never fail the insert.
- **Auth failures (401 / 403):** not the same as 429. When Capital.com rejects a stored API key on login (e.g. `error.invalid.api.key`), `trading_handler` returns a structured `details` error and `_process_webhook_background` calls this endpoint with `event_type` **`invalid_api_key`** (HTTP 401) or **`login_failed`** (HTTP 403) and **`source: webhook_queue`**. Admin **email** for those two `event_type`s is only sent when `source` is `webhook_queue` (trading path); other modules always pass `send_email: false` and never generate admin email.
- **Migration:** `migrations/051_create_capital_api_logs.sql` (run via `php migrations/051_run_capital_api_logs_migration.php`).

#### Background job sources (always `send_email: false`)

Background workers use `src/capital_api_logs_client.py` (`post_capital_api_log`) to append rows without admin email. Each uses a stable `source` tag:

| Caller | `source` value | `CapitalComAPI` mode |
|--------|---------------|----------------------|
| `fetch_balances.py` | `fetch_balances` | `session_retry_on_429=False` |
| `fetch_active_positions.py` | `fetch_active_positions` | `session_retry_on_429=False` |
| `fetch_transactions.py` | `fetch_transactions` | `session_retry_on_429=False` |
| `accounts_listener.py` session loop | `accounts_listener_session` | `session_retry_on_429=False` |

When `session_retry_on_429=False`, `CapitalComAPI.login()` makes a **single** attempt; on 429 it sets `_last_login_status_code = 429` and returns `False` immediately so the loop can skip the account and continue (0.5s inter-account sleep for fetchers, 2s for accounts_listener). No admin email is sent, and no requeue occurs — the account is simply skipped until the next scheduled cycle.

`event_type` mapping for background skips: `rate_limited` (429), `invalid_api_key` (401), `login_failed` (403).

### Tuning constants (`src/config.py`)

| Constant | Default | Purpose |
|----------|---------|---------|
| `BALANCE_LOOP_INTERVAL` | 180s (3 min) | `fetch_balances.py` loop sleep between full runs |
| `TRANSACTION_LOOP_INTERVAL` | 300s (5 min) | `fetch_transactions.py` loop sleep between full runs |
| `POSITIONS_LOOP_INTERVAL` | 180s (3 min) | `fetch_active_positions.py` loop sleep between full runs |
| `LOGIN_LOOP_INTERVAL` | 60s (1 min) | `accounts_listener` session-refresh loop sleep |
| `WEBHOOK_INTER_ACCOUNT_DELAY` | 1s | Sleep between consecutive account calls in one job |
| `WEBHOOK_QUEUE_MAXSIZE` | 200 | Max queued jobs before 503 is returned |
| `WEBHOOK_RATE_LIMIT_COOLDOWN_SEC` | 60s | Cooldown stamped on a tail-requeued rate-limited job |
| `WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES` | 2 | Max cooldown requeues before drop |
| `CAPITAL_API_LOG_SECRET` | _string_ | Shared secret for `flask/log_capital_api_event.php` |

### Queue is in-memory

Jobs are **lost on Flask restart**. This is an accepted trade-off -- an external queue (Redis, DB table) was explicitly out of scope. At current signal frequency (20-40/day) and burst size (<=10), the queue will typically be empty during any planned restart.