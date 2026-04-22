"""Central configuration for the trading bot and fetch scripts (`src.config`).

Comment/uncomment the API_BASE_URL line you want before running the bot.
"""

# API Base URL
API_BASE_URL = "http://localhost/sinegu-api"  # Local development
#API_BASE_URL = "http://localhost:8081/sinegu-api"  # Local development
#API_BASE_URL = "https://api.andrea-orcelinvest.com"
#API_BASE_URL = "https://api.sinegualfamily.com"

# Balance Fetching Configuration
BALANCE_LOOP_INTERVAL = 180  # seconds (3 minutes) — how often to fetch balances

# Transaction Fetching Configuration
TRANSACTION_LOOP_INTERVAL = 10  # seconds - How often to fetch transactions
TRANSACTION_MAX_RETRIES = 3  #  3 Maximum retries for API calls
TRANSACTION_RETRY_DELAY = 2  # 2 Seconds to wait between retries

# Positions Fetching Configuration
POSITIONS_LOOP_INTERVAL = 180  # seconds (3 minutes) — how often to fetch active positions

# Login Loop Configuration (session reuse - tokens valid 10 min after last use)
LOGIN_LOOP_INTERVAL = 10  # seconds (5 min) - How often to refresh Capital.com session tokens

# Accounts listener (receives PHP webhook when broker connected; forwards to main.py refresh)
ACCOUNTS_LISTENER_PORT = 5001
ACCOUNTS_LISTENER_SECRET = "sinegu-accounts-listener-secret"  # Must match BOT_LISTENER_SECRET in PHP config
MAIN_APP_URL = "http://localhost:5000"  # main.py Flask app (for listener to call /admin/refresh_bot)

# Must match secret in flask/disable_account.php (manual disable via PHP — not used by accounts_listener).
DISABLE_ACCOUNT_SECRET = "sinegu-disable-account-secret"

# When fetch_accounts API fails (e.g. WAMP down), wait this many seconds before retrying (avoids socket spam)
ACCOUNTS_API_BACKOFF = 30

# ---------------------------------------------------------------------------
# Webhook queue — serialises TradingView signals through one worker thread to
# avoid saturating the Capital.com rate limit during NYC burst windows.
# ---------------------------------------------------------------------------

# Seconds to sleep between consecutive account Capital calls within one job.
# With 300 enabled accounts, one job takes ~300s end-to-end — acceptable given
# the "slower is better than missing" policy.
WEBHOOK_INTER_ACCOUNT_DELAY = 1

# Maximum number of unprocessed jobs buffered before /webhook returns 503.
# Low daily volume (20–40 trades) means this should never be hit in practice.
WEBHOOK_QUEUE_MAXSIZE = 200

# Quick retry attempts when Capital returns 429 and zero accounts succeeded.
# A short sleep (WEBHOOK_RATE_LIMIT_QUICK_SLEEP_SEC) is used between each.
WEBHOOK_RATE_LIMIT_MAX_QUICK_RETRIES = 3
WEBHOOK_RATE_LIMIT_QUICK_SLEEP_SEC = 2

# After all quick retries are exhausted, sleep this long then try once more.
WEBHOOK_RATE_LIMIT_LONG_SLEEP_SEC = 10

# Maximum number of times the same job is re-queued at the tail of the queue.
# After this cap the job is dropped with a critical log (never re-queued again).
WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES = 5
