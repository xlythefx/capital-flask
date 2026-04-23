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
TRANSACTION_LOOP_INTERVAL = 300  # seconds (5 minutes) — how often to fetch transactions
TRANSACTION_MAX_RETRIES = 3  #  3 Maximum retries for API calls
TRANSACTION_RETRY_DELAY = 2  # 2 Seconds to wait between retries

# Positions Fetching Configuration
POSITIONS_LOOP_INTERVAL = 180  # seconds (3 minutes) — how often to fetch active positions

# Login Loop Configuration (accounts_listener session refresh; tokens valid ~10 min after last use)
LOGIN_LOOP_INTERVAL = 60  # seconds (1 minute) — how often the accounts listener refreshes sessions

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

# Rate-limit policy: when Capital.com returns 429 and zero accounts executed,
# the worker does NOT quick-retry. It immediately tail-requeues the job with a
# cooldown timestamp and moves on to the next job, so unrelated alerts are not
# blocked behind a cooling job.
#
# When the cooled job reaches the front of the queue again, the worker sleeps
# the remainder of the cooldown (often 0 if other jobs kept it busy), then
# retries once. After WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES requeues the job is
# dropped with a CRITICAL log + a "rate_limited_dropped" capital_api_logs row.
WEBHOOK_RATE_LIMIT_COOLDOWN_SEC = 60
WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES = 2

# Bot-only PHP endpoint for capital_api_logs + alert emails.
# Must match $CAPITAL_API_LOG_SECRET in flask/config_bot_listener.php.
CAPITAL_API_LOG_SECRET = "sinegu-capital-log-secret"
