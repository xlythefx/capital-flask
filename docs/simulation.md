> **Document date:** 20 April 2026  
> **Scope:** Webhook queue worker, pacing, 429 policy (`src/main.py`, `src/config.py`).

# Webhook queue — how it works and simulation test cases

This document describes the **current** behaviour of `POST /webhook` in `src/main.py` after the queue + worker + 429 policy was added, and gives **manual test cases** you can run (no automated harness in-repo).

---

## How everything works now

### Request path (happy path)

1. TradingView (or `curl`) sends **JSON** to `POST /webhook`.
2. Flask validates `secret`, parses `action`, `symbol` / `ticker`, optional `strategy`, `price`, `type=demo`, etc.
3. If `WEBHOOK_ENABLED` is false → **503** with `{"error": "Webhook is disabled"}`.
4. Otherwise the handler builds a **job tuple**  
   `(action, ticker, price_value, is_demo_only, strategy, explicit_strategy_from_payload, requeue_depth)`  
   with `requeue_depth = 0` and calls `_webhook_queue.put_nowait(job)`.
5. If the bounded queue is full (`WEBHOOK_QUEUE_MAXSIZE`) → **503** with a “queue full” message (TradingView sees back-pressure).
6. On success the HTTP response is **200** immediately with `accepted: true` and a `queue_size` hint. **No Capital.com work happens inside the request**; the worker does it asynchronously.
7. A **single daemon thread** `_webhook_worker` pulls jobs **one at a time** from `_webhook_queue` and calls `_process_webhook_background(...)` for each job.

### Inside one job (`_process_webhook_background`)

1. Reloads strategy enable flags from the PHP API (so toggles apply without restart).
2. If the payload included a non-empty `strategy` and it is **globally disabled** → returns a small summary with `skipped: "strategy_disabled_globally"` (no fan-out, no retry storm).
3. Refreshes account session data, then loops **every enabled account** (skipping billing / demo-only mismatches as before).
4. For each account that actually runs a handler, records `details[account_name]`; `accounts_executed` counts accounts whose result **does not** have `error == "rate_limited"`.
5. After **each** account iteration that reached the try block (including errors), sleeps **`WEBHOOK_INTER_ACCOUNT_DELAY`** seconds to pace Capital.com.
6. Sets `rate_limited` if **any** detail has `error == "rate_limited"`, logs the JSON summary, returns the dict.

### Worker retry / requeue (429)

All of this runs **after** the HTTP 200 was already sent to TradingView.

| Condition | Behaviour |
|-----------|-----------|
| Not `rate_limited` | Job done; next queue item. |
| `rate_limited` and `accounts_executed == 0` | Up to **3** additional full passes separated by **`WEBHOOK_RATE_LIMIT_QUICK_SLEEP_SEC`** (default 2s). If still all-429, sleep **`WEBHOOK_RATE_LIMIT_LONG_SLEEP_SEC`** (10s) and run **one** more full pass. If **still** all-429, **`put_nowait`** same job at tail with `requeue_depth + 1` (cap **`WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES`**); over cap → CRITICAL log and drop. |
| `rate_limited` and `accounts_executed > 0` | **No** full replay, **no** tail requeue (duplicate-order risk). CRITICAL log “Partial 429”. |

### What did not change

- Fetch scripts and `accounts_listener` are **separate processes**; they do not share this in-memory queue.
- Restarting Flask **drops** queued jobs (in-memory only).

---

## Preconditions for manual tests

- WAMP / PHP API up; `fetch_bot_config.php` returns valid JSON.
- `python -m src.main` (or your Tk launcher) running with **`WEBHOOK_ENABLED` true** and correct `WEBHOOK_SECRET` from DB config.
- For live Capital tests: use **demo** accounts or a symbol you accept risking.

Constants to tune during tests live in **`src/config.py`**: `WEBHOOK_*`.

---

## Test cases

Use `curl` from any shell (replace host, secret, and body as needed).

### TC-01 — Valid webhook accepted (200)

**Steps**

```http
POST http://localhost:5000/webhook
Content-Type: application/json

{"secret":"<your_webhook_secret>","action":"BUY","symbol":"TESTEPIC"}
```

**Expected**

- HTTP **200**, JSON includes `"accepted": true`, `"message": "Webhook queued for processing"`, numeric `queue_size`.
- Logs: `WEBHOOK RECEIVED`, then later `[QUEUE] ▶ Processing job`, then `Execution summary` with `details` per account.

---

### TC-02 — Wrong secret (403)

**Body:** same as TC-01 but wrong `secret`.

**Expected:** **403**, `Unauthorized`. Nothing enqueued.

---

### TC-03 — Missing action or ticker (400)

**Body:** `{"secret":"<ok>"}` only.

**Expected:** **400**, `Missing action or ticker`. Nothing useful enqueued.

---

### TC-04 — Webhook disabled (503)

**Steps:** Toggle `WEBHOOK_ENABLED` off via your existing admin path (or temporarily set in code / env if you expose it).

**Expected:** **503**, `Webhook is disabled`.

---

### TC-05 — Queue back-pressure (503) — simulation only

**Goal:** Prove `queue.Full` path without filling 200 real jobs.

**Approach (pick one):**

- Temporarily set `WEBHOOK_QUEUE_MAXSIZE = 2` in `src/config.py`, restart Flask, fire **3+** valid webhooks as fast as possible without waiting for the worker to drain. **Revert after test.**

**Expected:** Third POST returns **503** with `queue full` / `Server busy` style body; logs error mentioning queue full.

---

### TC-06 — Single worker serialisation (ordering)

**Steps:** Send **three** valid webhooks in quick succession (same or different tickers).

**Expected:** Logs show `[QUEUE] ▶ Processing job` for job A, full `Execution summary` for A, then B, then C — **never** two interleaved `Execution summary` blocks for two different jobs at the same time.

---

### TC-07 — Inter-account pacing

**Steps:** With **N** enabled accounts (even 3 is enough), set `WEBHOOK_INTER_ACCOUNT_DELAY = 2`, send one BUY.

**Expected:** Wall-clock for one job is at least roughly **N × 2 seconds** (plus API latency), visible in log timestamps between per-account work.

---

### TC-08 — Global strategy skip (no worker crash)

**Steps:** Payload includes `"strategy":"<name>"` that is **disabled** in your strategies API; rest valid.

**Expected:** 200 + queued; worker processes job; summary includes `skipped: "strategy_disabled_globally"` (or check logs for skip message). **No** `AttributeError` in worker.

---

### TC-09 — Full-job 429 ladder (requires mock or real 429)

**Ideal:** Unit test with `handle_add` monkeypatched to return `{"error": "rate_limited"}` for all accounts — not shipped here.

**Manual (fragile):** Trigger real Capital 429 on all accounts in one pass (hard to guarantee).

**Expected if all accounts return rate_limited every time:**

1. Initial `_process_webhook_background` + up to **3** quick retries (2s apart) + **10s** sleep + one more pass.
2. If still all-429: log requeue at tail; when processed again, `requeue_depth` increments until cap, then CRITICAL drop.

---

### TC-10 — Partial 429 (critical log, no duplicate replay)

**Setup:** Requires mixed behaviour: first account succeeds, later account returns `rate_limited` in the same job (often only reproducible under load or with a test double).

**Expected:** CRITICAL log containing `Partial 429` and `Job NOT re-queued`. Subsequent accounts in **that** pass may still be missing fills — operational follow-up, not automatic replay.

---

### TC-11 — Restart drops queue

**Steps:** POST a valid webhook, **immediately** kill Flask before the worker finishes, restart app.

**Expected:** That job is **lost** (no durable queue). Documented trade-off.

---

### TC-12 — Demo-only routing

**Body:** add `"type": "demo"`.

**Expected:** Live accounts skipped with log “Skipping - type=demo”; demo accounts processed as before.

---

## Trace checklist (what to grep in logs)

| Log fragment | Meaning |
|--------------|---------|
| `WEBHOOK RECEIVED FROM TRADINGVIEW` | Request hit Flask. |
| `Webhook queued for processing` | Returned 200 (check JSON in client). |
| `[QUEUE] ▶ Processing job` | Worker dequeued a job. |
| `Execution summary:` | One full fan-out pass completed. |
| `Rate-limited (0 accounts executed)` | Quick retry path. |
| `Still rate-limited after quick retries` | About to sleep 10s + one more pass. |
| `Re-queueing job at tail` | End requeue. |
| `Partial 429` | Partial success + 429; no safe replay. |
| `Max requeue depth` / `Queue full — cannot requeue` | Safety caps hit. |

---

## Optional next step (not in repo)

Automated tests would `pytest` Flask `test_client` for TC-01–TC-04 and monkeypatch `_process_webhook_background` for TC-09–TC-10. Say if you want that scaffold added.
