#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
SineguAlerts v3.4 — Multi-Account Trading Bot
- FIXED-size pyramids per increment
- Capital.com multi-account
- Telegram alerts (FIRST/INCREMENT/EXIT) stile originale
- /status con piramidi attive e blocco invoice
- Database-backed state persistence + auto-sync startup
- PHP API endpoints for database access
"""

import os
import json
import logging
import time
from datetime import datetime, timedelta
from threading import Lock, Thread
from typing import Dict, Any, List, Optional, Tuple

import requests
from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
import queue
from .config import (
    API_BASE_URL,
    WEBHOOK_INTER_ACCOUNT_DELAY,
    WEBHOOK_QUEUE_MAXSIZE,
    WEBHOOK_RATE_LIMIT_COOLDOWN_SEC,
    WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES,
    CAPITAL_API_LOG_SECRET,
)
from . import telegram_utils
from .telegram_utils import tg_send, tg_menu
from .tg_commands import TelegramCommandHandler
from .trading_handler import (
    handle_add as _handle_add,
    handle_sell as _handle_sell,
    handle_exit as _handle_exit,
    is_master_at_max_increments as _is_master_at_max_increments
)
from .capital_api import CapitalComAPI, _safe_float
from .position_sync import positions_by_asset_to_sync_rows

# Configuration (inline - removed config.py dependency)
CAPITAL_API_ENABLED = True
DEFAULT_VIRTUAL_CAPITAL = 1000.0
TELEGRAM_NOTIFICATIONS_ENABLED = True
BASE_DIR = os.path.expanduser("~/Desktop/SineguAuto")
LOG_FILE = os.path.join(BASE_DIR, "sinegualerts.log")

# Ensure local storage folder exists on import.
os.makedirs(BASE_DIR, exist_ok=True)

# Backwards compatibility alias
DEFAULT_CAPITAL = DEFAULT_VIRTUAL_CAPITAL

# ============================================================================
# CONFIG
# ============================================================================
VERSION = "3.4"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logging.info("⚙️ Configuration loaded (inline)")
logging.info(f"🌐 API base URL: {API_BASE_URL}")


# ============================================================================
# Load Bot Config from Database
# ============================================================================

def load_bot_config_from_api(config_id=5163321):
    url = f"{API_BASE_URL}/flask/fetch_bot_config.php"
    try:
        resp = requests.get(url, params={"id": config_id}, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
        
        if not payload.get("success"):
            error_msg = payload.get("error", "Unknown error")
            logging.critical(f"❌ Failed to load bot config from API: {error_msg}")
            raise SystemExit(f"Cannot continue without bot config: {error_msg}")
        
        config = payload.get("config", {})
        if not config:
            logging.critical(f"❌ Bot config returned empty from database")
            raise SystemExit("Cannot continue: bot config is empty")
        
        logging.info(f"✅ Bot config loaded from database (ID: {config_id})")
        return config
    except requests.exceptions.RequestException as exc:
        logging.critical(f"❌ Unable to load bot config from API ({url}): {exc}")
        raise SystemExit(f"Cannot continue without bot config: {exc}")
    except Exception as exc:
        logging.critical(f"❌ Error loading bot config: {exc}")
        raise SystemExit(f"Cannot continue: {exc}")


# Load bot config from database (required - no fallback)
_bot_config = load_bot_config_from_api()

# Extract required values
TELEGRAM_TOKEN = _bot_config.get("telegram_token")
TELEGRAM_CHAT_ID = str(_bot_config.get("telegram_chat_id")) if _bot_config.get("telegram_chat_id") else None
AUTHORIZED_USER_ID = str(_bot_config.get("authorized_user_id")) if _bot_config.get("authorized_user_id") else None
WEBHOOK_SECRET = str(_bot_config.get("webhook_secret") or "").strip()

# Validate required config values
if not TELEGRAM_TOKEN:
    logging.critical("❌ TELEGRAM_TOKEN not found in database")
    raise SystemExit("Cannot continue: TELEGRAM_TOKEN is required")
if not TELEGRAM_CHAT_ID:
    logging.critical("❌ TELEGRAM_CHAT_ID not found in database")
    raise SystemExit("Cannot continue: TELEGRAM_CHAT_ID is required")
if not AUTHORIZED_USER_ID:
    logging.critical("❌ AUTHORIZED_USER_ID not found in database")
    raise SystemExit("Cannot continue: AUTHORIZED_USER_ID is required")
if not WEBHOOK_SECRET:
    logging.critical("❌ WEBHOOK_SECRET not found in database")
    raise SystemExit("Cannot continue: WEBHOOK_SECRET is required")

logging.info("✅ All bot config values loaded and validated")

# Display loaded bot config (mask sensitive values)
def mask_token(token):
    """Mask token for display (show first 10 chars + ...)"""
    if not token or len(token) < 10:
        return "***"
    return f"{token[:10]}...{token[-4:]}" if len(token) > 14 else f"{token[:10]}..."

logging.info("=" * 60)
logging.info("📋 BOT CONFIGURATION LOADED FROM DATABASE")
logging.info("=" * 60)
logging.info(f"  🤖 Telegram Token: {mask_token(TELEGRAM_TOKEN)}")
logging.info(f"  💬 Telegram Chat ID: {TELEGRAM_CHAT_ID}")
logging.info(f"  👤 Authorized User ID: {AUTHORIZED_USER_ID}")
logging.info(f"  🔐 Webhook Secret: {mask_token(WEBHOOK_SECRET)}")
if _bot_config.get("bot_status"):
    logging.info(f"  ⚡ Bot Status: {_bot_config.get('bot_status')}")
if _bot_config.get("notes"):
    notes = _bot_config.get("notes")
    if len(notes) > 50:
        notes = notes[:50] + "..."
    logging.info(f"  📝 Notes: {notes}")
if _bot_config.get("updated_at"):
    logging.info(f"  🕒 Last Updated: {_bot_config.get('updated_at')}")
logging.info("=" * 60)

# Update telegram_utils module with loaded config values
telegram_utils.TELEGRAM_TOKEN = TELEGRAM_TOKEN
telegram_utils.TELEGRAM_CHAT_ID = TELEGRAM_CHAT_ID
telegram_utils.AUTHORIZED_USER_ID = AUTHORIZED_USER_ID

def load_accounts_from_api():
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logging.critical(f"❌ Unable to load accounts from API ({url}): {exc}")
        raise SystemExit("Cannot continue without account data")

    accounts = {}
    for user in payload.get("users", []):
        name = user.get("name")
        if not name:
            continue
        accounts[name] = {
            "id": user.get("id"),
            "uni_id": user.get("uni_id"),
            "api_key": user.get("api_key"),
            "identifier": user.get("email"),
            "password": user.get("password"),
            "demo": bool(user.get("demo")),
            "enabled": bool(user.get("enabled", 1)),
            "cst": user.get("cst"),
            "x_security_token": user.get("x_security_token"),
            "session_last_used_at": user.get("session_last_used_at"),
            "has_overdue_billing": bool(user.get("has_overdue_billing", 0)),
        }

    if not accounts:
        logging.critical("❌ No accounts returned by API. Update the database before starting the bot.")
        raise SystemExit("Account list is empty")

    logging.info(f"✅ Loaded {len(accounts)} accounts from API")
    return accounts


def refresh_accounts_session_data():
    """
    Refresh ACCOUNTS from API so we have latest session tokens (cst, x_security_token, session_last_used_at)
    written by accounts_listener (session refresh). On failure (network/API error), leave ACCOUNTS unchanged. Does not raise.
    """
    global ACCOUNTS, ACCOUNT_NAME_TO_ID, ACCOUNT_ID_TO_NAME
    try:
        url = f"{API_BASE_URL}/flask/fetch_accounts.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logging.debug(f"[API] Could not refresh accounts for session data: {exc}")
        return
    accounts = {}
    for user in payload.get("users", []):
        name = user.get("name")
        if not name:
            continue
        accounts[name] = {
            "id": user.get("id"),
            "uni_id": user.get("uni_id"),
            "api_key": user.get("api_key"),
            "identifier": user.get("email"),
            "password": user.get("password"),
            "demo": bool(user.get("demo")),
            "enabled": bool(user.get("enabled", 1)),
            "cst": user.get("cst"),
            "x_security_token": user.get("x_security_token"),
            "session_last_used_at": user.get("session_last_used_at"),
            "has_overdue_billing": bool(user.get("has_overdue_billing", 0)),
        }
    if not accounts:
        return
    ACCOUNTS = accounts
    ACCOUNT_NAME_TO_ID = {name: info.get("id") for name, info in ACCOUNTS.items() if info.get("id")}
    ACCOUNT_ID_TO_NAME = {info.get("id"): name for name, info in ACCOUNTS.items() if info.get("id")}
    telegram_handler.accounts = ACCOUNTS
    telegram_handler.accounts_by_id = {cfg.get("id"): name for name, cfg in ACCOUNTS.items() if cfg.get("id") is not None}
    logging.debug("[API] Refreshed accounts with latest session data from DB")


ACCOUNTS = load_accounts_from_api()
ACCOUNT_NAME_TO_ID = {name: info.get("id") for name, info in ACCOUNTS.items() if info.get("id")}
ACCOUNT_ID_TO_NAME = {info.get("id"): name for name, info in ACCOUNTS.items() if info.get("id")}

logging.info("🗄️ Database access via PHP API endpoints")

logging.info(f"⚙️ Capital.com API enabled: {CAPITAL_API_ENABLED}")
logging.info(f"💶 Default virtual capital (mock mode): {DEFAULT_CAPITAL}")
logging.info(f"📨 Telegram notifications enabled: {TELEGRAM_NOTIFICATIONS_ENABLED}")

# ============================================================================
# Assets configuration (PHP API-backed)
# ============================================================================

MAX_INCREMENTS_DEFAULT = 10
BASE_SIZE_DEFAULT = 0.001


def load_assets_from_api():
    """
    Load asset configuration (max_increments, base_size) from PHP API.
    Returns tuple: (max_increments_dict, max_increments_default, base_sizes_dict, base_size_default)
    Throws exception if API call fails or no assets found.
    """
    url = f"{API_BASE_URL}/flask/fetch_assets.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except requests.exceptions.RequestException as exc:
        error_msg = f"Unable to load assets from API ({url}): {exc}"
        logging.critical(f"❌ {error_msg}")
        raise SystemExit(f"Cannot continue without asset data: {error_msg}")
    except ValueError as exc:
        error_msg = f"Invalid JSON response from assets API: {exc}"
        logging.critical(f"❌ {error_msg}")
        raise SystemExit(error_msg)
    
    if not payload.get("success"):
        error_msg = payload.get("error", "Unknown error from assets API")
        logging.critical(f"❌ Assets API returned error: {error_msg}")
        raise SystemExit(f"Cannot continue: {error_msg}")
    
    assets = payload.get("assets", [])
    if not assets:
        error_msg = "No assets returned by API. Update the database before starting the bot."
        logging.critical(f"❌ {error_msg}")
        raise SystemExit(error_msg)
    
    max_increments = {}
    base_sizes = {}
    
    # Log detailed asset information
    logging.info("=" * 80)
    logging.info("📊 ASSETS LOADED FROM DATABASE")
    logging.info("=" * 80)
    
    for asset in assets:
        ticker = asset.get("ticker")
        if not ticker:
            continue
        max_inc = int(asset.get("max_increments", MAX_INCREMENTS_DEFAULT))
        base_size = float(asset.get("base_size", BASE_SIZE_DEFAULT))
        enabled = bool(asset.get("enabled", True))
        
        max_increments[ticker] = max_inc
        base_sizes[ticker] = base_size
        
        logging.info(f"  ✅ {ticker:8s} | Max Increments: {max_inc:3d} | Base Size: {base_size:10.6f} | Enabled: {enabled}")
    
    logging.info("=" * 80)
    logging.info(f"✅ Total: {len(max_increments)} assets loaded from API")
    logging.info("=" * 80)
    
    return (
        max_increments,
        MAX_INCREMENTS_DEFAULT,
        base_sizes,
        BASE_SIZE_DEFAULT
    )


def reload_assets():
    """
    Reload assets configuration from PHP API.
    Updates global MAX_INCREMENTS and BASE_SIZES dictionaries.
    Returns True on success, raises exception on error.
    """
    global MAX_INCREMENTS, BASE_SIZES
    try:
        MAX_INCREMENTS, _, BASE_SIZES, _ = load_assets_from_api()
        logging.info("✅ Assets configuration reloaded successfully")
        return True
    except Exception as exc:
        logging.error(f"❌ Failed to reload assets: {exc}")
        raise


def normalize_strategy_key_for_policy(raw: str) -> str:
    """
    Map webhook / trade strategy strings to canonical DB keys (React: VWAP-Deviation, mean_reversion, trend_momentum).
    Unknown keys are returned trimmed unchanged for DB lookup.
    """
    if not raw:
        return ""
    s = raw.strip()
    sl = s.lower().replace(" ", "_").replace("-", "_")
    if sl == "vwap_deviation":
        return "VWAP-Deviation"
    if sl == "mean_reversion":
        return "mean_reversion"
    if sl == "trend_momentum":
        return "trend_momentum"
    return s


def load_strategies_from_api(log_success: bool = True) -> Dict[str, bool]:
    """
    Load global strategy enabled flags from PHP API (strategies table).
    Missing API or empty response → {} (all strategies allowed until configured).
    """
    url = f"{API_BASE_URL}/flask/fetch_strategies.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logging.warning(f"⚠️ Could not load strategies from API ({url}): {exc} — treating all as enabled")
        return {}
    if not payload.get("success"):
        logging.warning(f"⚠️ Strategies API returned error: {payload.get('error')} — treating all as enabled")
        return {}
    out: Dict[str, bool] = {}
    for row in payload.get("strategies", []) or []:
        k = row.get("strategy_key")
        if not k:
            continue
        key = str(k).strip()
        out[key] = bool(int(row.get("enabled", 1)))
    if log_success:
        logging.info(f"✅ Loaded {len(out)} global strategy flags from API")
    return out


def reload_strategies() -> None:
    """Reload STRATEGY_ENABLED from PHP API (call after admin toggles)."""
    global STRATEGY_ENABLED
    STRATEGY_ENABLED = load_strategies_from_api()


def is_strategy_globally_enabled(raw_strategy: str) -> bool:
    """False only when strategies table has enabled=0 for this key (or canonical alias)."""
    nk = normalize_strategy_key_for_policy(raw_strategy)
    if not nk:
        return True
    for key in (nk, raw_strategy.strip()):
        if key in STRATEGY_ENABLED:
            return STRATEGY_ENABLED[key]
    return True


# Load assets configuration at startup
try:
    MAX_INCREMENTS, MAX_INCREMENTS_DEFAULT, BASE_SIZES, BASE_SIZE_DEFAULT = load_assets_from_api()
except SystemExit:
    raise
except Exception as exc:
    logging.critical(f"❌ Failed to load assets: {exc}")
    raise SystemExit(f"Cannot start bot without assets configuration: {exc}")

STRATEGY_ENABLED: Dict[str, bool] = load_strategies_from_api()

# ============================================================================
# App & State
# ============================================================================
app = Flask(__name__)
# Enable CORS for frontend API calls
try:
    from flask_cors import CORS
    CORS(app, resources={r"/api/*": {"origins": "*"}})  # Allow all origins for /api/* routes
except ImportError:
    # Fallback: Manual CORS headers if flask-cors is not installed
    @app.after_request
    def after_request(response):
        if request.path.startswith('/api/'):
            response.headers.add('Access-Control-Allow-Origin', '*')
            response.headers.add('Access-Control-Allow-Headers', 'Content-Type')
            response.headers.add('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
        return response

state_lock = Lock()
WEBHOOK_ENABLED = True  # Global flag to control webhook processing

# ---------------------------------------------------------------------------
# Webhook trade queue — single worker serialises all TradingView signals so
# Capital.com is never hit by multiple parallel orders at the same time.
# Jobs are tuples: (action, ticker, price_value, is_demo_only, strategy,
#                   explicit_strategy_from_payload, requeue_depth)
# requeue_depth starts at 0 and is incremented each time a job is sent back
# to the tail of the queue after exhausting retry attempts.
# ---------------------------------------------------------------------------
_webhook_queue: queue.Queue = queue.Queue(maxsize=WEBHOOK_QUEUE_MAXSIZE)

# SSE (Server-Sent Events) for real-time balance updates
# Store SSE clients by uni_id: {uni_id: [queue1, queue2, ...]}
sse_clients: Dict[str, list] = {}
sse_lock = Lock()



def get_account_id(account_name):
    return ACCOUNT_NAME_TO_ID.get(account_name)


def db_fetch_positions():
    """
    Fetch all positions grouped by account and ticker via PHP API.
    Returns dict: {account_name: {ticker: count, ...}, ...}
    """
    try:
        url = f"{API_BASE_URL}/flask/fetch_positions.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed fetching positions: {error_msg}")
            return {}
        
        positions = result.get("positions", [])
        data = {name: {} for name in ACCOUNTS.keys()}
        
        for row in positions:
            account_id = row.get("account_id")
            account_name = ACCOUNT_ID_TO_NAME.get(account_id)
            if not account_name:
                continue
            ticker = row.get("ticker")
            count = int(row.get("position_count") or 0)
            data.setdefault(account_name, {})[ticker] = count
        
        return data
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed fetching positions: {exc}")
        return {}
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error fetching positions: {exc}")
        return {}


def db_get_position_count(account_name, ticker):
    """
    Get position count for a specific account and ticker via PHP API.
    Returns int: number of positions
    """
    account_id = get_account_id(account_name)
    if not account_id:
        return 0
    
    try:
        url = f"{API_BASE_URL}/flask/get_position_count.php"
        params = {"account_id": account_id, "ticker": ticker}
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed getting position count for {account_name}/{ticker}: {error_msg}")
            return 0
        
        return int(result.get("count", 0))
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed getting position count for {account_name}/{ticker}: {exc}")
        return 0
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error getting position count for {account_name}/{ticker}: {exc}")
        return 0


# is_master_at_max_increments moved to trading_handler.py


def db_fetch_account_balances():
    """
    Fetch all account balances via PHP API.
    Returns dict: {account_id: balance, ...}
    """
    try:
        url = f"{API_BASE_URL}/flask/fetch_account_balances.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed fetching account balances: {error_msg}")
            return {}
        
        balances = {}
        for row in result.get("balances", []):
            account_id = row.get("id")
            if account_id is None:
                continue
            try:
                account_key = int(account_id)
            except (TypeError, ValueError):
                continue
            balances[account_key] = float(row.get("balance") or 0.0)
        
        return balances
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed fetching account balances: {exc}")
        return {}
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error fetching account balances: {exc}")
        return {}


def db_insert_position(
    account_name,
    ticker,
    price=None,
    unrealized_pnl=None,
    deal_id=None,
    side: Optional[str] = None,
    strategy: Optional[str] = None,
):
    """
    Insert a new position via PHP API.

    Args:
        account_name: Account name
        ticker: Ticker symbol
        price: Entry price (optional, from market order fill)
        unrealized_pnl: Unrealized P&L at open (optional, from position.upl)
        deal_id: Capital.com permanent deal id (optional)
        side: BUY or SELL (direction of the opening order)
        strategy: Strategy label from webhook payload (optional)
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] ❌ Position insert failed for {account_name}/{ticker} → missing account_id")
        return

    payload: Dict[str, Any] = {
        "account_id": account_id,
        "ticker": ticker,
    }
    if price is not None:
        payload["price"] = float(price)
    if unrealized_pnl is not None:
        payload["unrealized_pnl"] = float(unrealized_pnl)
    if deal_id is not None and str(deal_id).strip() != "":
        payload["deal_id"] = str(deal_id).strip()
    if side is not None and str(side).strip() != "":
        payload["side"] = str(side).strip().upper()
    if strategy is not None and str(strategy).strip() != "":
        payload["strategy"] = str(strategy).strip()

    try:
        url = f"{API_BASE_URL}/flask/insert_position.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()

        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed inserting position for {account_name}/{ticker}: {error_msg}")
            return

        extra = f", deal_id={payload['deal_id']}" if payload.get("deal_id") else ""
        extra += f", side={payload['side']}" if payload.get("side") else ""
        extra += f", strategy={payload['strategy']}" if payload.get("strategy") else ""
        logging.info(
            f"[API] ✅ Position inserted: account_id={account_id} ({account_name}), "
            f"ticker={ticker}, price={price if price is not None else 0.0:.2f}, "
            f"unrealized_pnl={unrealized_pnl if unrealized_pnl is not None else 0.0:.2f}{extra}"
        )
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed inserting position for {account_name}/{ticker}: {exc}")
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error inserting position for {account_name}/{ticker}: {exc}")


def db_clear_positions(account_name):
    """
    Clear all positions for an account via PHP API.
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] ❌ Clear positions failed for {account_name} → missing account_id")
        return
    
    payload = {
        "account_id": account_id
    }
    
    try:
        url = f"{API_BASE_URL}/flask/clear_positions.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed clearing positions for {account_name}: {error_msg}")
            return
        
        deleted_count = result.get("deleted_count", 0)
        logging.info(
            f"[API] ✅ Cleared {deleted_count} position(s) for account_id={account_id} ({account_name})"
        )
        return deleted_count
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed clearing positions for {account_name}: {exc}")
        return 0
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error clearing positions for {account_name}: {exc}")
        return 0


def db_delete_position_by_deal_id(account_name, deal_id: str):
    """Delete one open position row by Capital.com deal id (after a successful close)."""
    account_id = get_account_id(account_name)
    if not account_id:
        logging.debug(f"[API] Skip delete-by-deal for {account_name} → missing account_id")
        return
    did = str(deal_id).strip()
    if not did:
        return
    payload = {"account_id": account_id, "deal_id": did}
    try:
        url = f"{API_BASE_URL}/flask/delete_position.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        if not result.get("success"):
            logging.warning(
                f"[API] delete_position by deal_id failed for {account_name}: {result.get('error', 'Unknown')}"
            )
            return
        logging.debug(f"[API] ✅ Deleted position row deal_id={did[:20]}... ({account_name})")
    except requests.exceptions.RequestException as exc:
        logging.warning(f"[API] delete_position by deal_id request failed: {exc}")


def db_delete_position(account_name, ticker):
    """
    Delete all positions for an account and ticker via PHP API.
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] ❌ Position delete failed for {account_name}/{ticker} → missing account_id")
        return
    
    payload = {
        "account_id": account_id,
        "ticker": ticker
    }
    
    try:
        url = f"{API_BASE_URL}/flask/delete_position.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed deleting position for {account_name}/{ticker}: {error_msg}")
            return
        
        logging.info(
            f"[API] ✅ Position deleted successfully: account_id={account_id} ({account_name}), "
            f"ticker={ticker} (all positions for this ticker closed)"
        )
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed deleting position for {account_name}/{ticker}: {exc}")
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error deleting position for {account_name}/{ticker}: {exc}")


def db_replace_positions(account_name, positions_by_asset):
    """
    Sync positions for an account with the current Capital.com snapshot via PHP.

    Uses ``POST .../flask/sync_positions.php`` (upsert by ``deal_id``, update PnL/price,
    delete broker-closed legs). Does **not** clear the whole account first.

    ``positions_by_asset`` shape is unchanged (per-ticker int or dict with count/prices/pnls/deal_ids).
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.debug(f"[API] Skipping position sync for {account_name} → missing account_id")
        return

    rows = positions_by_asset_to_sync_rows(positions_by_asset)
    if not rows:
        logging.debug(f"[API] No position rows to sync for {account_name} — skipping")
        return

    try:
        url = f"{API_BASE_URL}/flask/sync_positions.php"
        resp = requests.post(
            url,
            json={"account_id": account_id, "positions": rows},
            timeout=60,
        )
        resp.raise_for_status()
        result = resp.json()
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ sync_positions failed for {account_name}: {error_msg}")
            return
        upserted = result.get("upserted", len(rows))
        deleted = result.get("deleted_orphans")
        extra = f", deleted_orphans={deleted}" if deleted is not None else ""
        logging.info(
            f"[API] ✅ Positions synced for {account_name}: upserted={upserted}{extra} "
            f"({len(positions_by_asset)} tickers in snapshot, {len(rows)} legs)"
        )
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ sync_positions request failed for {account_name}: {exc}")
    except Exception as exc:
        logging.error(f"[API] ❌ Failed syncing positions for {account_name}: {exc}")


def db_insert_trade(
    account_name,
    ticker,
    pnl,
    pnl_percentage,
    closed_positions,
    price=None,
    deal_ids=None,
    strategy: Optional[str] = None,
    side: Optional[str] = None,
):
    """
    Insert a completed trade via PHP API.

    deal_ids: Optional comma-separated sorted Capital.com deal IDs for this exit (idempotency).
    side: Optional LONG / SHORT (which side was closed).
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] ❌ Trade insert failed for {account_name}/{ticker} → missing account_id")
        return
    
    price_value = price if price is not None else 0.0
    date_closed = datetime.now().strftime('%Y-%m-%d')
    time_closed = datetime.now().strftime('%H:%M:%S')
    
    payload = {
        "account_id": account_id,
        "ticker": ticker,
        "pnl": float(pnl),
        "pnl_percentage": float(pnl_percentage),
        "closed_positions": int(closed_positions),
        "price": price_value,
        "date_closed": date_closed,
        "time_closed": time_closed,
    }
    if strategy:
        payload["strategy"] = str(strategy)
    if deal_ids is not None and deal_ids != "":
        payload["deal_ids"] = deal_ids
    if side is not None and str(side).strip() != "":
        payload["side"] = str(side).strip().upper()

    try:
        url = f"{API_BASE_URL}/flask/insert_trade.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed inserting trade for {account_name}/{ticker}: {error_msg}")
            return
        
        logging.info(
            f"[API] ✅ Trade inserted successfully: account_id={account_id} ({account_name}), "
            f"ticker={ticker}, PnL=${pnl:.2f} ({pnl_percentage:+.2f}%), "
            f"closed_positions={closed_positions}, price=${price_value:.2f}, "
            f"date={date_closed}, time={time_closed}"
        )
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed inserting trade for {account_name}/{ticker}: {exc}")
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error inserting trade for {account_name}/{ticker}: {exc}")

def db_check_transaction_exists(account_name, transaction_type, amount, date=None):
    """
    Check if a transaction already exists in the database (prevent duplicates).
    Args:
        account_name: Account name (e.g., 'master')
        transaction_type: Type of transaction
        amount: Transaction amount
        date: Transaction date (YYYY-MM-DD, optional)
    Returns:
        True if exists, False otherwise
    """
    account_id = get_account_id(account_name)
    if not account_id:
        return False
    
    try:
        url = f"{API_BASE_URL}/flask/check_transaction_exists.php"
        params = {
            "account_id": account_id,
            "type": transaction_type,
            "amount": float(amount)
        }
        if date:
            params["date"] = date
        
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if result.get("success"):
            return result.get("exists", False)
        return False
    except Exception as exc:
        logging.debug(f"[API] Error checking transaction existence: {exc}")
        return False


def db_insert_transaction(account_name, transaction_type, amount, balance_after=None, check_duplicate=True):
    """
    Insert a capital transaction into the database via PHP API.
    Optionally checks for duplicates before inserting.
    Args:
        account_name: Account name (e.g., 'master')
        transaction_type: Type of transaction ('deposit', 'withdrawal', 'trade', etc.)
        amount: Transaction amount (positive or negative)
        balance_after: Account balance after this transaction
        check_duplicate: If True, check if transaction already exists before inserting
    Returns:
        Transaction ID if successful, None otherwise
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] Cannot insert transaction for {account_name} → missing account_id")
        return None
    
    # Check for duplicate if requested
    if check_duplicate:
        transaction_date = datetime.now().strftime("%Y-%m-%d")
        if db_check_transaction_exists(account_name, transaction_type, amount, transaction_date):
            logging.debug(f"[API] ⚠️ Transaction already exists, skipping: {account_name}, {transaction_type}, {amount}")
            return None
    
    account_config = ACCOUNTS.get(account_name, {})
    uni_id = account_config.get("uni_id")
    
    payload = {
        "account_id": account_id,
        "type": transaction_type,
        "amount": float(amount)
    }
    
    if uni_id:
        payload["uni_id"] = uni_id
    
    if balance_after is not None:
        payload["balance_after"] = float(balance_after)
    
    try:
        url = f"{API_BASE_URL}/flask/insert_transaction.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed inserting transaction for {account_name}: {error_msg}")
            return None
        
        transaction_id = result.get("transaction_id")
        logging.debug(f"[API] ✅ Inserted transaction for {account_name}: type={transaction_type}, amount={amount}, id={transaction_id}")
        return transaction_id
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed inserting transaction for {account_name}: {exc}")
        return None
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error inserting transaction for {account_name}: {exc}")
        return None


def db_insert_trading_transaction(
    account_name,
    transaction_type,
    ticker,
    price,
    pnl=None,
    size=None,
    increment=None,
    side: Optional[str] = None,
    deal_id: Optional[str] = None,
    unrealized_pnl: Optional[float] = None,
    strategy: Optional[str] = None,
):
    """
    Insert a trading transaction (Entry/Exit) into capital_trades_transactions table via PHP API.
    
    Args:
        account_name: Account name (e.g., 'master')
        transaction_type: 'entry' or 'exit'
        ticker: Trading pair (e.g., 'BTCUSD', 'LLY')
        price: Entry/Exit price
        pnl: Profit/Loss (only for exit transactions, optional)
        size: Position size (optional, mainly for entry)
        increment: Increment number (optional, mainly for entry)
        side: BUY / SELL (entry) or LONG / SHORT (exit leg), optional
        deal_id: Capital deal id or comma-separated ids on exit, optional
        unrealized_pnl: Open PnL at entry snapshot, optional
        strategy: Optional strategy label from webhook
    
    Returns:
        Transaction ID if successful, None otherwise
    """
    account_id = get_account_id(account_name)
    if not account_id:
        logging.warning(f"[API] ❌ Trading transaction insert failed for {account_name} → missing account_id")
        return None
    
    payload = {
        "account_id": account_id,
        "ticker": str(ticker).upper(),
        "type": str(transaction_type).lower(),
        "price": float(price)
    }
    
    if pnl is not None:
        payload["pnl"] = float(pnl)
    if size is not None:
        payload["size"] = float(size)
    if increment is not None:
        payload["increment"] = int(increment)
    if side is not None and str(side).strip() != "":
        payload["side"] = str(side).strip().upper()
    if deal_id is not None and str(deal_id).strip() != "":
        payload["deal_id"] = str(deal_id).strip()
    if unrealized_pnl is not None:
        payload["unrealized_pnl"] = float(unrealized_pnl)
    if strategy is not None and str(strategy).strip() != "":
        payload["strategy"] = str(strategy).strip()
    
    try:
        url = f"{API_BASE_URL}/flask/insert_trading_transaction.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed inserting trading transaction for {account_name}/{ticker}: {error_msg}")
            return None
        
        transaction_id = result.get("transaction_id")
        logging.info(
            f"[API] ✅ Trading transaction inserted: account_id={account_id} ({account_name}), "
            f"type={transaction_type}, ticker={ticker}, price={price}, "
            f"pnl={pnl if pnl is not None else 'N/A'}, id={transaction_id}"
        )
        return transaction_id
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed inserting trading transaction for {account_name}/{ticker}: {exc}")
        return None
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error inserting trading transaction for {account_name}/{ticker}: {exc}")
        return None


def db_log_capital_api_event(
    event_type: str,
    *,
    account_name: Optional[str] = None,
    account_id: Optional[int] = None,
    ticker: Optional[str] = None,
    action: Optional[str] = None,
    http_status: Optional[int] = None,
    source: Optional[str] = None,
    message: Optional[str] = None,
    send_email: bool = True,
) -> None:
    """
    Append a capital_api_logs row via flask/log_capital_api_event.php and optionally
    email the configured admin recipients. Used by the webhook worker on rate-limit
    episodes (one call per episode start, plus a final call on drop).

    For **invalid API key** / **login** credential failures (`invalid_api_key`, `login_failed`),
    email is only sent when ``source="webhook_queue"`` (TradingView webhook path that runs
    ``trading_handler``). Any other source still writes a log row if called, but suppresses
    email so background jobs (balances, positions, transactions) cannot spam admins if
    wired to this helper later.

    Failures are logged only — never raised — so logging never blocks trade flow.
    """
    if account_id is None and account_name:
        try:
            account_id = ACCOUNT_NAME_TO_ID.get(account_name)
        except Exception:
            account_id = None

    # Credential events: only email from the webhook trading path, not from other modules.
    _auth_email_event_types = frozenset({"invalid_api_key", "login_failed"})
    if event_type in _auth_email_event_types and (source or "").strip() != "webhook_queue":
        if send_email:
            logging.info(
                f"[API] log_capital_api_event: email skipped for {event_type} (source={source!r} "
                f"— only 'webhook_queue' sends admin mail for this event type)"
            )
        send_email = False

    payload: Dict[str, Any] = {
        "secret": CAPITAL_API_LOG_SECRET,
        "event_type": event_type,
        "send_email": bool(send_email),
    }
    if account_id is not None:
        payload["account_id"] = int(account_id)
    if account_name:
        payload["account_name"] = str(account_name)
    if ticker:
        payload["ticker"] = str(ticker).upper()
    if action:
        payload["action"] = str(action).upper()
    if http_status is not None:
        payload["http_status"] = int(http_status)
    if source:
        payload["source"] = str(source)
    if message:
        payload["message"] = str(message)

    try:
        url = f"{API_BASE_URL}/flask/log_capital_api_event.php"
        resp = requests.post(url, json=payload, timeout=15)
        if resp.status_code != 200:
            logging.warning(
                f"[API] ⚠️ log_capital_api_event HTTP {resp.status_code}: {resp.text[:200]}"
            )
            return
        result = resp.json()
        if not result.get("success"):
            logging.warning(f"[API] ⚠️ log_capital_api_event failed: {result.get('error')}")
            return
        logging.info(
            f"[API] ✅ capital_api_logs row id={result.get('log_id')} "
            f"event={event_type} account={account_name} ticker={ticker} "
            f"emails_sent={result.get('email_sent_count', 0)}"
        )
    except requests.exceptions.RequestException as exc:
        logging.warning(f"[API] ⚠️ log_capital_api_event request failed: {exc}")
    except Exception as exc:
        logging.warning(f"[API] ⚠️ log_capital_api_event unexpected error: {exc}")


def db_fetch_trading_transactions(account_name=None, ticker=None, transaction_type=None, limit=100, offset=0):
    """
    Fetch trading transactions from capital_trades_transactions table via PHP API.
    
    Args:
        account_name: Account name to filter by (optional)
        ticker: Ticker to filter by (optional)
        transaction_type: 'entry' or 'exit' to filter by (optional)
        limit: Maximum number of results (default: 100)
        offset: Pagination offset (default: 0)
    
    Returns:
        Dictionary with 'transactions' list, 'total', 'limit', 'offset'
    """
    params = {
        "limit": int(limit),
        "offset": int(offset)
    }
    
    if account_name:
        account_id = get_account_id(account_name)
        if account_id:
            params["account_id"] = account_id
    
    if ticker:
        params["ticker"] = str(ticker).upper()
    
    if transaction_type:
        params["type"] = str(transaction_type).lower()
    
    try:
        url = f"{API_BASE_URL}/flask/fetch_trading_transactions.php"
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed fetching trading transactions: {error_msg}")
            return {"transactions": [], "total": 0, "limit": limit, "offset": offset}
        
        return {
            "transactions": result.get("transactions", []),
            "total": result.get("total", 0),
            "limit": result.get("limit", limit),
            "offset": result.get("offset", offset)
        }
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed fetching trading transactions: {exc}")
        return {"transactions": [], "total": 0, "limit": limit, "offset": offset}
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error fetching trading transactions: {exc}")
        return {"transactions": [], "total": 0, "limit": limit, "offset": offset}


def db_delete_trading_transaction(transaction_id):
    """
    Delete a trading transaction from capital_trades_transactions table via PHP API.
    
    Args:
        transaction_id: ID of the transaction to delete
    
    Returns:
        True if successful, False otherwise
    """
    try:
        url = f"{API_BASE_URL}/flask/delete_trading_transaction.php"
        payload = {"transaction_id": int(transaction_id)}
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed deleting trading transaction {transaction_id}: {error_msg}")
            return False
        
        logging.info(f"[API] ✅ Trading transaction deleted: id={transaction_id}")
        return True
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed deleting trading transaction {transaction_id}: {exc}")
        return False
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error deleting trading transaction {transaction_id}: {exc}")
        return False


def db_get_account_deposit_amount(account_name):
    """
    Get deposit_amount (initial deposit) for an account from database via PHP API.
    Returns float or None if not found.
    """
    account_id = get_account_id(account_name)
    account_config = ACCOUNTS.get(account_name, {})
    account_email = account_config.get("identifier") or account_config.get("email")
    
    if not account_id and not account_email:
        return None
    
    try:
        url = f"{API_BASE_URL}/flask/fetch_account_balances.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            return None
        
        # Find the account by id or email
        for row in result.get("balances", []):
            if account_id and row.get("id") == account_id:
                deposit = row.get("deposit_amount")
                return float(deposit) if deposit is not None else None
            if account_email and row.get("email") == account_email:
                deposit = row.get("deposit_amount")
                return float(deposit) if deposit is not None else None
        
        return None
    except Exception as exc:
        logging.debug(f"[API] Error getting deposit_amount for {account_name}: {exc}")
        return None


def db_update_account_session(account_id, cst: str, x_security_token: str):
    """Persist session tokens to DB after re-login (for session reuse)."""
    try:
        url = f"{API_BASE_URL}/flask/update_account_session.php"
        resp = requests.post(url, json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token}, timeout=10)
        if resp.ok and resp.json().get("success"):
            logging.debug(f"[API] Session updated for account_id={account_id}")
    except Exception as exc:
        logging.warning(f"[API] Failed to update session for account_id={account_id}: {exc}")


def db_update_account_balance(account_name, balance=None, unrealized_pnl=None, equity=None, deposit_amount=None, broker_accountID=None, currency_type=None):
    """
    Update account balance in database via PHP API.
    
    NOTE: realized_pnl is NOT updated here - it's always calculated from trades table (SUM of pnl column)
    Never use realized_pnl as fallback - always calculate from trades table
    
    currency_type: Currency from Capital.com API (e.g., "EURd", "USD") - always updates if provided
    """
    account_id = get_account_id(account_name)
    account_config = ACCOUNTS.get(account_name, {})
    account_email = account_config.get("identifier") or account_config.get("email")
    
    if not account_id and not account_email:
        logging.debug(f"[API] Skipping balance update for {account_name} → missing account_id/email")
        return
    
    payload = {}
    if account_id:
        payload["account_id"] = account_id
    else:
        payload["email"] = account_email
    
    if balance is not None:
        payload["balance"] = float(balance)
    # realized_pnl is NOT passed - always calculated from trades table
    if unrealized_pnl is not None:
        payload["unrealized_pnl"] = float(unrealized_pnl)
    if equity is not None:
        payload["equity"] = float(equity)
    elif deposit_amount is not None and unrealized_pnl is not None:
        # Auto-calculate equity: deposit_amount + unrealized_pnl
        payload["equity"] = float(deposit_amount) + float(unrealized_pnl)
    if deposit_amount is not None:
        payload["deposit_amount"] = float(deposit_amount)
    if broker_accountID is not None:
        payload["broker_accountID"] = str(broker_accountID)
    if currency_type is not None:
        payload["currency_type"] = str(currency_type)  # Always update currency_type if provided (formatting handled in PHP backend)
    
    if len(payload) <= 1:  # Only account_id/email, no fields to update
        logging.debug(f"[API] No balance/unrealized_pnl/equity/deposit_amount/broker_accountID/currency_type data to update for {account_name}")
        return
    
    try:
        url = f"{API_BASE_URL}/flask/update_account_balance.php"
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed updating balance for {account_name}: {error_msg}")
            return
        
        # Get uni_id for this account to notify SSE clients
        uni_id = None
        try:
            # Fetch account details to get uni_id
            accounts_url = f"{API_BASE_URL}/accounts_list.php"
            accounts_resp = requests.get(accounts_url, timeout=5)
            if accounts_resp.status_code == 200:
                accounts_data = accounts_resp.json()
                if accounts_data.get("success"):
                    for acc in accounts_data.get("accounts", []):
                        if (account_id and acc.get("id") == account_id) or (account_email and acc.get("email") == account_email):
                            uni_id = acc.get("uni_id")
                            break
        except Exception as exc:
            logging.debug(f"Could not fetch uni_id for SSE notification: {exc}")
        
        # Notify SSE clients if uni_id found
        if uni_id:
            try:
                # Fetch updated account data to send to clients
                account_data_url = f"{API_BASE_URL}/accounts_list.php"
                account_data_resp = requests.get(account_data_url, timeout=5)
                if account_data_resp.status_code == 200:
                    account_data_result = account_data_resp.json()
                    if account_data_result.get("success"):
                        user_accounts = [acc for acc in account_data_result.get("accounts", []) if acc.get("uni_id") == uni_id]
                        if user_accounts:
                            # Calculate totals
                            # Note: accounts_list.php already calculates realized_pnl from trades table
                            totals = {
                                "balance": sum(float(acc.get("balance", 0) or 0) for acc in user_accounts),
                                "deposit_amount": sum(float(acc.get("deposit_amount", 0) or 0) for acc in user_accounts),
                                "initial_deposit": sum(float(acc.get("initial_deposit", acc.get("deposit_amount", 0)) or 0) for acc in user_accounts),
                                "unrealized_pnl": sum(float(acc.get("unrealized_pnl", 0) or 0) for acc in user_accounts),
                                "realized_pnl": sum(float(acc.get("realized_pnl", 0) or 0) for acc in user_accounts),  # Already calculated from trades by accounts_list.php
                                "equity": sum(float(acc.get("equity", 0) or 0) for acc in user_accounts),
                                "currency_type": user_accounts[0].get("currency_type", "USD") if user_accounts else "USD"
                            }
                            notify_sse_clients(uni_id, {
                                "type": "balance_updated",
                                "totals": totals,
                                "accounts": user_accounts,
                                "timestamp": datetime.now().isoformat()
                            })
            except Exception as exc:
                logging.debug(f"Error notifying SSE clients: {exc}")
        
        updated_fields = []
        if balance is not None:
            updated_fields.append(f"balance={balance}")
        # realized_pnl is NOT updated - always calculated from trades table
        if unrealized_pnl is not None:
            updated_fields.append(f"unrealized_pnl={unrealized_pnl}")
        if equity is not None or (deposit_amount is not None and unrealized_pnl is not None):
            equity_val = equity if equity is not None else (float(deposit_amount) + float(unrealized_pnl))
            updated_fields.append(f"equity={equity_val}")
        if deposit_amount is not None:
            updated_fields.append(f"deposit_amount={deposit_amount}")
        if broker_accountID is not None:
            updated_fields.append(f"broker_accountID={broker_accountID}")
        
        logging.info(
            f"[API] ✅ Updated metrics for {account_name}: {', '.join(updated_fields)}"
        )
    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed updating balance for {account_name}: {exc}")
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error updating balance for {account_name}: {exc}")


def perform_account_balance_refresh(account_name: str):
    account_config = ACCOUNTS.get(account_name)
    account_id = get_account_id(account_name)

    if not account_config:
        message = "Account not configured"
        logging.error(f"[{account_name}] ❌ {message}")
        return {
            "success": False,
            "account_name": account_name,
            "account_id": account_id,
            "message": message,
        }, 404

    if not account_config.get("enabled", True):
        logging.info(f"[{account_name}] ⏭️ Skipping refresh (disabled)")
        return {
            "success": True,
            "account_name": account_name,
            "account_id": account_id,
            "updated": False,
            "disabled": True,
            "message": "Account disabled",
        }, 200

    try:
        api = CapitalComAPI(
            account_config["api_key"],
            account_config["identifier"],
            account_config["password"],
            account_config.get("demo", False),
            account_name=account_name,
            cst=account_config.get("cst"),
            security_token=account_config.get("x_security_token"),
            session_last_used_at=account_config.get("session_last_used_at"),
            account_id=account_config.get("id"),
            db_update_session_callback=db_update_account_session,
        )
        info = api.get_account_info(db_update_account_balance=db_update_account_balance)
        if not info:
            message = "Unable to fetch account info"
            logging.error(f"[{account_name}] ❌ {message}")
            return {
                "success": False,
                "account_name": account_name,
                "account_id": account_id,
                "message": message,
            }, 502

        balance_value = info.get("balance")
        available_value = info.get("available")
        currency = info.get("currency")
        unrealized_pnl = info.get("unrealized_pnl") or info.get("profitLoss", 0.0)
        deposit_amount = info.get("deposit")
        equity = info.get("equity")
        if equity is None and deposit_amount is not None:
            equity = float(deposit_amount) + float(unrealized_pnl)

        logging.debug(
            f"[{account_name}] 🔍 Account info extracted: balance={balance_value}, "
            f"unrealized_pnl={unrealized_pnl}, equity={equity}, deposit={deposit_amount}, deposit_key_exists={'deposit' in info}"
        )

        updated = balance_value is not None
        if updated:
            # Pass deposit_amount if the key exists in the response
            # This handles both 0.0 and positive values, but skips if key doesn't exist
            deposit_to_update = info.get("deposit") if "deposit" in info else None
            unrealized_pnl = info.get("unrealized_pnl") or info.get("profitLoss", 0.0)
            equity_value = info.get("equity")
            if equity_value is None and deposit_to_update is not None:
                equity_value = float(deposit_to_update) + float(unrealized_pnl)
            
            # Extract broker_accountID and currency from primaryAccount
            primary_account = info.get("primaryAccount", {})
            broker_account_id = primary_account.get("accountId") if primary_account else None
            currency_value = primary_account.get("currency") if primary_account else info.get("currency")
            
            db_update_account_balance(
                account_name,
                balance=balance_value,
                unrealized_pnl=unrealized_pnl,
                equity=equity_value,
                deposit_amount=deposit_to_update,
                broker_accountID=broker_account_id,
                currency_type=currency_value  # Pass currency from Capital.com API
            )
            logging.info(
                f"[{account_name}] 📊 Balance refresh completed: balance={balance_value}, "
                f"unrealized_pnl={unrealized_pnl}, equity={equity_value}, deposit={deposit_to_update}, "
                f"broker_accountID={broker_account_id}"
            )

        return {
            "success": True,
            "account_name": account_name,
            "account_id": account_id,
            "updated": bool(updated),
            "balance": float(balance_value) if balance_value is not None else None,
            "available": float(available_value) if available_value is not None else None,
            "equity": float(equity) if equity is not None else None,
            "unrealized_pnl": float(unrealized_pnl) if unrealized_pnl is not None else None,
            "profit_loss": float(unrealized_pnl) if unrealized_pnl is not None else None,  # Backward compatibility
            "deposit": float(deposit_amount) if deposit_amount is not None else None,
            "currency": currency,
        }, 200

    except Exception as exc:  # noqa: BLE001
        logging.error(f"[{account_name}] ❌ Refresh error: {exc}")
        return {
            "success": False,
            "account_name": account_name,
            "account_id": account_id,
            "message": str(exc),
        }, 500

def load_state():
    data = {name: {} for name in ACCOUNTS.keys()}
    try:
        db_positions = db_fetch_positions()
        for name, positions in db_positions.items():
            data[name] = positions
        logging.info("✅ State loaded from database via PHP API")
    except Exception as exc:
        logging.warning(f"⚠️ Failed to load state from database: {exc} — using in-memory state only")

    logging.info(f"📊 Current state: {json.dumps(data, indent=2)}")
    return data

positions_state = load_state()

# Track entries to compute P&L fallback
entry_prices = {name: {} for name in ACCOUNTS.keys()}

# Wrapper function for is_master_at_max_increments
def is_master_at_max_increments(ticker):
    """Wrapper for is_master_at_max_increments from trading_handler."""
    return _is_master_at_max_increments(
        ticker=ticker,
        api_base_url=API_BASE_URL,
        max_increments=MAX_INCREMENTS,
        max_increments_default=MAX_INCREMENTS_DEFAULT,
        positions_state=positions_state
    )

# ============================================================================
# Capital.com client - moved to capital_api.py
# ============================================================================

# ============================================================================
# Stats helpers (winrate, %PnL, avgs) - removed unused _calc_stats
# ============================================================================




telegram_handler = TelegramCommandHandler(
    version=VERSION,
    tg_send=tg_send,
    tg_menu=tg_menu,
    authorized_user_id=str(AUTHORIZED_USER_ID),
    telegram_token=TELEGRAM_TOKEN,
    db_fetch_positions=db_fetch_positions,
    db_fetch_account_balances=db_fetch_account_balances,
    accounts=ACCOUNTS,
    positions_state=positions_state,
    state_lock=state_lock,
    capital_api_enabled=CAPITAL_API_ENABLED,
    capital_api_cls=CapitalComAPI,
    max_increments=MAX_INCREMENTS,
    max_increments_default=MAX_INCREMENTS_DEFAULT,
    db_update_account_balance=db_update_account_balance,
    db_replace_positions=db_replace_positions,
)

# ============================================================================
# Trading ALERTS (ADD / EXIT)
# ============================================================================
# Wrapper functions to call trading_handler with proper dependencies
def handle_add(account_name, account_config, ticker, price, strategy: Optional[str] = None):
    """Wrapper for handle_add from trading_handler."""
    return _handle_add(
        account_name=account_name,
        account_config=account_config,
        ticker=ticker,
        price=price,
        capital_api_enabled=CAPITAL_API_ENABLED,
        capital_api_cls=CapitalComAPI,
        positions_state=positions_state,
        entry_prices=entry_prices,
        state_lock=state_lock,
        db_get_position_count=db_get_position_count,
        db_insert_position=db_insert_position,
        db_update_account_balance=db_update_account_balance,
        db_insert_trading_transaction=db_insert_trading_transaction,
        max_increments=MAX_INCREMENTS,
        max_increments_default=MAX_INCREMENTS_DEFAULT,
        base_sizes=BASE_SIZES,
        base_size_default=BASE_SIZE_DEFAULT,
        api_base_url=API_BASE_URL,
        db_update_session_callback=db_update_account_session,
        strategy=strategy,
    )


def handle_sell(account_name, account_config, ticker, price, strategy: Optional[str] = None):
    """Wrapper for handle_sell from trading_handler (SELL / short)."""
    return _handle_sell(
        account_name=account_name,
        account_config=account_config,
        ticker=ticker,
        price=price,
        capital_api_enabled=CAPITAL_API_ENABLED,
        capital_api_cls=CapitalComAPI,
        positions_state=positions_state,
        entry_prices=entry_prices,
        state_lock=state_lock,
        db_get_position_count=db_get_position_count,
        db_insert_position=db_insert_position,
        db_update_account_balance=db_update_account_balance,
        db_insert_trading_transaction=db_insert_trading_transaction,
        max_increments=MAX_INCREMENTS,
        max_increments_default=MAX_INCREMENTS_DEFAULT,
        base_sizes=BASE_SIZES,
        base_size_default=BASE_SIZE_DEFAULT,
        api_base_url=API_BASE_URL,
        db_update_session_callback=db_update_account_session,
        strategy=strategy,
    )


def handle_exit(account_name, account_config, ticker, price, direction_filter=None, strategy: Optional[str] = None):
    """Wrapper for handle_exit from trading_handler.
    direction_filter: None=close all (long-only pairs), 'BUY'=close all long, 'SELL'=close all short.
    strategy: optional strategy name to persist with the exit trade (stored in trades.strategy).
    """
    return _handle_exit(
        account_name=account_name,
        account_config=account_config,
        ticker=ticker,
        price=price,
        capital_api_enabled=CAPITAL_API_ENABLED,
        capital_api_cls=CapitalComAPI,
        positions_state=positions_state,
        entry_prices=entry_prices,
        state_lock=state_lock,
        db_get_position_count=db_get_position_count,
        db_delete_position=db_delete_position,
        db_insert_trade=db_insert_trade,
        db_update_account_balance=db_update_account_balance,
        db_insert_trading_transaction=db_insert_trading_transaction,
        db_update_session_callback=db_update_account_session,
        db_delete_position_by_deal_id=db_delete_position_by_deal_id,
        direction_filter=direction_filter,
        strategy=strategy,
    )


# ============================================================================
# Telegram commands & callbacks (polling)
# ============================================================================
last_update_id = 0

def get_telegram_updates():
    global last_update_id
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/getUpdates"
    params = {"offset": last_update_id + 1, "timeout": 30, "allowed_updates": ["message", "callback_query"]}
    try:
        resp = requests.get(url, params=params, timeout=35)
        if resp.status_code == 200:
            data = resp.json()
            if data.get("ok"):
                return data.get("result", [])
    except Exception as e:
        logging.error(f"❌ Error getting Telegram updates: {e}")
    return []

def handle_help_command():
    telegram_handler.send_help()

def build_status_message():
    return telegram_handler.build_status_message()

def handle_status_command(chat_id=None):
    telegram_handler.send_status(chat_id)

def handle_sync_command(chat_id=None):
    telegram_handler.perform_sync(chat_id)


def handle_accounts_command(chat_id=None):
    telegram_handler.send_accounts_snapshot(chat_id)


def handle_help():
    telegram_handler.send_help()

def handle_telegram_command(message):
    telegram_handler.handle_command(message)

def handle_callback_query(callback_query):
    telegram_handler.handle_callback(callback_query)

def telegram_polling_loop():
    global last_update_id
    logging.info("🔄 Telegram polling started")
    while True:
        try:
            updates = get_telegram_updates()
            for update in updates:
                update_id = update.get("update_id")
                if update_id:
                    last_update_id = max(last_update_id, update_id)

                if "callback_query" in update:
                    handle_callback_query(update["callback_query"])
                    continue

                message = update.get("message")
                if message and (message.get("text") or "").startswith("/"):
                    handle_telegram_command(message)

            time.sleep(2)
        except Exception as e:
            logging.error(f"❌ Error in Telegram polling loop: {e}")
            time.sleep(5)

# ============================================================================
# Admin API
# ============================================================================
@app.route("/admin/balances/refresh", methods=["POST"])
def http_refresh_balances():
    if not CAPITAL_API_ENABLED:
        return jsonify({
            "success": False,
            "message": "Capital.com API is disabled; balance refresh unavailable.",
        }), 503

    payload = request.get_json(silent=True) or {}
    account_id_value = payload.get("account_id")

    if account_id_value is not None:
        try:
            account_id_int = int(account_id_value)
        except (TypeError, ValueError):
            return jsonify({
                "success": False,
                "message": "Invalid account_id supplied.",
            }), 400

        account_name = ACCOUNT_ID_TO_NAME.get(account_id_int)
        if not account_name:
            return jsonify({
                "success": False,
                "message": f"Account with id {account_id_int} not found.",
            }), 404

        result, status_code = perform_account_balance_refresh(account_name)
        result["status"] = status_code

        if not result.get("success", False):
            return jsonify({
                "success": False,
                "message": result.get("message", "Failed to refresh account balance."),
                "account": result,
            }), status_code

        return jsonify({
            "success": True,
            "accounts": [result],
        }), 200

    results = []
    successful_count = 0
    failed_count = 0
    total_count = len(ACCOUNTS)

    for account_name in sorted(ACCOUNTS.keys()):
        result, status_code = perform_account_balance_refresh(account_name)
        result["status"] = status_code
        
        # Add account email/identifier for better error reporting
        account_config = ACCOUNTS.get(account_name, {})
        result["email"] = account_config.get("identifier") or account_config.get("email") or account_name
        
        if result.get("success", False):
            successful_count += 1
        else:
            failed_count += 1
        results.append(result)

    # Always return 200 with detailed results, even if some accounts failed
    success_message = f"{successful_count}/{total_count} accounts fetched balance successfully"
    if failed_count > 0:
        failed_accounts = [r for r in results if not r.get("success", False)]
        failed_details = [f"{r.get('account_name', 'Unknown')} ({r.get('email', 'N/A')})" for r in failed_accounts]
        return jsonify({
            "success": True,  # Changed to True to indicate partial success
            "message": success_message,
            "successful_count": successful_count,
            "failed_count": failed_count,
            "total_count": total_count,
            "failed_accounts": failed_details,
            "accounts": results,
        }), 200
    
    return jsonify({
        "success": True,
        "message": success_message,
        "successful_count": successful_count,
        "failed_count": failed_count,
        "total_count": total_count,
        "accounts": results,
    }), 200


@app.route("/admin/balances/refresh_by_broker", methods=["POST"])
def http_refresh_balances_by_broker():
    """
    Refresh account balance using broker_accountID.
    This endpoint allows refreshing a specific account by its broker_accountID
    instead of requiring the internal account_id.
    """
    if not CAPITAL_API_ENABLED:
        return jsonify({
            "success": False,
            "message": "Capital.com API is disabled; balance refresh unavailable.",
        }), 503

    payload = request.get_json(silent=True) or {}
    broker_account_id = payload.get("broker_accountID") or payload.get("broker_accountid")

    if not broker_account_id:
        return jsonify({
            "success": False,
            "message": "broker_accountID is required.",
        }), 400

    # Find account by broker_accountID
    # We need to fetch accounts from API to get broker_accountID mapping
    try:
        url = f"{API_BASE_URL}/flask/fetch_accounts.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload_data = resp.json()
        
        account_name = None
        for user in payload_data.get("users", []):
            user_broker_id = user.get("broker_accountID") or user.get("broker_accountid")
            if user_broker_id and str(user_broker_id) == str(broker_account_id):
                account_name = user.get("name")
                break
        
        if not account_name:
            return jsonify({
                "success": False,
                "message": f"Account with broker_accountID {broker_account_id} not found.",
            }), 404

        result, status_code = perform_account_balance_refresh(account_name)
        result["status"] = status_code

        if not result.get("success", False):
            return jsonify({
                "success": False,
                "message": result.get("message", "Failed to refresh account balance."),
                "account": result,
            }), status_code

        return jsonify({
            "success": True,
            "accounts": [result],
        }), 200

    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed to fetch accounts for broker_accountID lookup: {exc}")
        return jsonify({
            "success": False,
            "message": f"Failed to lookup account: {exc}",
        }), 500
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error refreshing by broker_accountID: {exc}")
        return jsonify({
            "success": False,
            "message": f"Unexpected error: {exc}",
        }), 500


def refresh_bot_configuration():
    """
    Reload accounts and assets configuration from database.
    Updates all global variables and handler references.
    Returns tuple: (success: bool, message: str, new_accounts: list)
    """
    global ACCOUNTS, ACCOUNT_NAME_TO_ID, ACCOUNT_ID_TO_NAME, MAX_INCREMENTS, BASE_SIZES, positions_state, entry_prices, STRATEGY_ENABLED
    
    try:
        # Reload accounts
        old_accounts = set(ACCOUNTS.keys())
        ACCOUNTS = load_accounts_from_api()
        ACCOUNT_NAME_TO_ID = {name: info.get("id") for name, info in ACCOUNTS.items() if info.get("id")}
        ACCOUNT_ID_TO_NAME = {info.get("id"): name for name, info in ACCOUNTS.items() if info.get("id")}
        
        # Update Telegram handler with new accounts
        telegram_handler.accounts = ACCOUNTS
        telegram_handler.accounts_by_id = {
            cfg.get("id"): name
            for name, cfg in ACCOUNTS.items()
            if cfg.get("id") is not None
        }
        
        # Update positions_state for new accounts
        new_accounts = set(ACCOUNTS.keys()) - old_accounts
        with state_lock:
            for account_name in new_accounts:
                if account_name not in positions_state:
                    positions_state[account_name] = {}
                if account_name not in entry_prices:
                    entry_prices[account_name] = {}
        
        # Reload assets
        reload_assets()

        reload_strategies()
        
        # Update telegram handler max_increments
        telegram_handler.max_increments = MAX_INCREMENTS
        telegram_handler.max_increments_default = MAX_INCREMENTS_DEFAULT
        
        new_accounts_list = list(new_accounts) if new_accounts else []
        logging.info(f"✅ Bot configuration refreshed: accounts and assets reloaded")
        if new_accounts_list:
            logging.info(f"🆕 New accounts detected: {', '.join(new_accounts_list)}")
        
        return True, "Bot refreshed successfully", new_accounts_list
    except Exception as e:
        logging.error(f"❌ Failed to refresh bot: {e}")
        return False, f"Failed to refresh bot: {str(e)}", []


def refresh_positions_from_db():
    """
    Refetch positions from the database and update in-memory positions_state.
    Call this after fetch_activePositions.py has synced so main.py has the latest.
    """
    global positions_state
    try:
        data = {name: {} for name in ACCOUNTS.keys()}
        db_positions = db_fetch_positions()
        for name, positions in db_positions.items():
            data[name] = positions
        with state_lock:
            positions_state.clear()
            positions_state.update(data)
        logging.info("✅ Positions state refreshed from database")
        return True, "Positions refreshed from database"
    except Exception as e:
        logging.error(f"❌ Failed to refresh positions from DB: {e}")
        return False, str(e)


# Set refresh callback for telegram handler (after function is defined)
telegram_handler.refresh_bot_callback = refresh_bot_configuration


@app.route("/admin/refresh_bot", methods=["POST"])
def http_refresh_bot():
    """Reload accounts and assets configuration."""
    success, message, new_accounts = refresh_bot_configuration()
    
    if success:
        return jsonify({
            "success": True,
            "message": message,
            "accounts_count": len(ACCOUNTS),
            "assets_count": len(MAX_INCREMENTS),
            "new_accounts": new_accounts,
        }), 200
    else:
        return jsonify({
            "success": False,
            "message": message,
        }), 500


@app.route("/admin/refresh_positions", methods=["POST"])
def http_refresh_positions():
    """Refetch positions from DB and update in-memory state (call after fetch_activePositions.py sync)."""
    success, message = refresh_positions_from_db()
    if success:
        return jsonify({
            "success": True,
            "message": message,
        }), 200
    return jsonify({
        "success": False,
        "message": message,
    }), 500


@app.route("/admin/sync_by_broker_account_id", methods=["POST"])
def http_sync_by_broker_account_id():
    """Sync a specific account by broker_accountID (positions, balances, deposits)."""
    global ACCOUNTS, ACCOUNT_NAME_TO_ID, ACCOUNT_ID_TO_NAME
    
    if not CAPITAL_API_ENABLED:
        return jsonify({
            "success": False,
            "message": "Capital.com API is disabled; sync unavailable.",
        }), 503

    payload = request.get_json(silent=True) or {}
    broker_account_id = payload.get("broker_accountID") or payload.get("broker_accountid")

    if not broker_account_id:
        return jsonify({
            "success": False,
            "message": "broker_accountID is required.",
        }), 400

    # Query database directly to find account_name by broker_accountID
    try:
        # Use accounts_list.php to get account by broker_accountID
        url = f"{API_BASE_URL}/accounts_list.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        accounts_data = resp.json()
        
        if not accounts_data.get("success") or not isinstance(accounts_data.get("accounts"), list):
            return jsonify({
                "success": False,
                "message": "Failed to fetch accounts from database.",
            }), 500
        
        account_name = None
        account_id = None
        for account in accounts_data.get("accounts", []):
            account_broker_id = account.get("broker_accountID") or account.get("broker_accountid")
            if account_broker_id and str(account_broker_id) == str(broker_account_id):
                account_name = account.get("name")
                account_id = account.get("id")
                break
        
        if not account_name:
            return jsonify({
                "success": False,
                "message": f"Account with broker_accountID {broker_account_id} not found in database.",
            }), 404

        account_config = ACCOUNTS.get(account_name)
        if not account_config:
            # If account not in loaded ACCOUNTS, reload accounts from API
            try:
                ACCOUNTS = load_accounts_from_api()
                ACCOUNT_NAME_TO_ID = {name: info.get("id") for name, info in ACCOUNTS.items() if info.get("id")}
                ACCOUNT_ID_TO_NAME = {info.get("id"): name for name, info in ACCOUNTS.items() if info.get("id")}
                account_config = ACCOUNTS.get(account_name)
            except Exception as e:
                logging.error(f"Failed to reload accounts: {e}")
            
            if not account_config:
                return jsonify({
                    "success": False,
                    "message": f"Account configuration not found for {account_name}. Please refresh bot configuration.",
                }), 404

        if not account_config.get("enabled", True):
            return jsonify({
                "success": True,
                "message": "Account is disabled",
                "account_name": account_name,
                "account_id": account_id,
                "skipped": True,
            }), 200

        try:
            api = CapitalComAPI(
                account_config["api_key"],
                account_config["identifier"],
                account_config["password"],
                account_config.get("demo", False),
                account_name=account_name,
                cst=account_config.get("cst"),
                security_token=account_config.get("x_security_token"),
                session_last_used_at=account_config.get("session_last_used_at"),
                account_id=account_config.get("id"),
                db_update_session_callback=db_update_account_session,
            )
            info = api.get_account_info(db_update_account_balance=db_update_account_balance)
            if not info:
                return jsonify({
                    "success": False,
                    "message": "Unable to fetch account info (login may have failed)",
                    "account_name": account_name,
                    "account_id": account_id,
                }), 502
            if info.get("balance") is not None:
                balance_value = info.get("balance")
                unrealized_pnl = info.get("unrealized_pnl") or info.get("profitLoss", 0.0)
                deposit_amount = info.get("deposit")
                equity_value = info.get("equity")
                if equity_value is None and deposit_amount is not None:
                    equity_value = float(deposit_amount) + float(unrealized_pnl)
                # Extract broker_accountID and currency from primaryAccount
                primary_account = info.get("primaryAccount", {})
                broker_account_id_from_api = primary_account.get("accountId") if primary_account else None
                currency_value = primary_account.get("currency") if primary_account else info.get("currency")
                db_update_account_balance(
                    account_name,
                    balance=balance_value,
                    unrealized_pnl=unrealized_pnl,
                    equity=equity_value,
                    deposit_amount=deposit_amount if deposit_amount is not None else None,
                    broker_accountID=broker_account_id_from_api,
                    currency_type=currency_value  # Pass currency from Capital.com API
                )
            
            positions = api.get_positions()
            if len(positions) == 0:
                return jsonify({
                    "success": True,
                    "message": "Capital.com returned 0 positions — DB and in-memory position state unchanged",
                    "account_name": account_name,
                    "account_id": account_id,
                    "positions_synced": 0,
                }), 200

            positions_by_asset = {}
            for p in positions:
                epic = p.get("market", {}).get("epic", "UNKNOWN")
                # Normalize epic to ticker: "GBP-JPY" -> "GBPJPY", "TAO-USD" -> "TAOUSD"
                ticker = epic.replace("-", "").upper() if "-" in epic else epic
                
                # Extract entry price from position.
                pos_node = p.get("position", {}) or {}
                entry_price = (
                    pos_node.get("openLevel")
                    or pos_node.get("level")
                    or pos_node.get("entryLevel")
                    or p.get("openLevel")
                    or p.get("level")
                    or p.get("entryLevel")
                    or 0.0
                )
                if isinstance(entry_price, (int, float)):
                    entry_price = float(entry_price)
                else:
                    entry_price = 0.0
                
                # Extract individual unrealized PnL from position.upl
                position_pnl = pos_node.get("upl") or 0.0
                if isinstance(position_pnl, (int, float)):
                    position_pnl = float(position_pnl)
                else:
                    position_pnl = 0.0
                
                # Initialize ticker if not exists
                if ticker not in positions_by_asset:
                    positions_by_asset[ticker] = {"count": 0, "prices": [], "pnls": [], "deal_ids": []}
                
                positions_by_asset[ticker]["count"] += 1
                positions_by_asset[ticker]["prices"].append(entry_price)
                positions_by_asset[ticker]["pnls"].append(position_pnl)
                positions_by_asset[ticker]["deal_ids"].append(api.resolve_open_position_deal_id(p))
            
            # Convert to old format for state (backward compatibility)
            state_positions = {ticker: data["count"] for ticker, data in positions_by_asset.items()}
            
            with state_lock:
                positions_state[account_name] = state_positions.copy()
            
            db_replace_positions(account_name, positions_by_asset)
            
            return jsonify({
                "success": True,
                "message": "Sync completed successfully",
                "account_name": account_name,
                "account_id": account_id,
                "positions_synced": len(positions),
            }), 200
            
        except Exception as e:
            logging.error(f"[{account_name}] ❌ Sync error: {e}")
            return jsonify({
                "success": False,
                "message": str(e),
                "account_name": account_name,
                "account_id": account_id,
            }), 500

    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed to fetch accounts for broker_accountID lookup: {exc}")
        return jsonify({
            "success": False,
            "message": f"Failed to lookup account: {exc}",
        }), 500
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error syncing by broker_accountID: {exc}")
        return jsonify({
            "success": False,
            "message": f"Unexpected error: {exc}",
        }), 500


@app.route("/admin/sync_balance_by_broker_account_id", methods=["POST"])
def http_sync_balance_by_broker_account_id():
    """Sync only balances (no positions) for a specific account by broker_accountID."""
    global ACCOUNTS, ACCOUNT_NAME_TO_ID, ACCOUNT_ID_TO_NAME
    
    if not CAPITAL_API_ENABLED:
        return jsonify({
            "success": False,
            "message": "Capital.com API is disabled; sync unavailable.",
        }), 503

    payload = request.get_json(silent=True) or {}
    broker_account_id = payload.get("broker_accountID") or payload.get("broker_accountid")

    if not broker_account_id:
        return jsonify({
            "success": False,
            "message": "broker_accountID is required.",
        }), 400

    # Query database directly to find account_name by broker_accountID
    try:
        # Use accounts_list.php to get account by broker_accountID
        url = f"{API_BASE_URL}/accounts_list.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        accounts_data = resp.json()
        
        if not accounts_data.get("success") or not isinstance(accounts_data.get("accounts"), list):
            return jsonify({
                "success": False,
                "message": "Failed to fetch accounts from database.",
            }), 500
        
        account_name = None
        account_id = None
        for account in accounts_data.get("accounts", []):
            account_broker_id = account.get("broker_accountID") or account.get("broker_accountid")
            if account_broker_id and str(account_broker_id) == str(broker_account_id):
                account_name = account.get("name")
                account_id = account.get("id")
                break
        
        if not account_name:
            return jsonify({
                "success": False,
                "message": f"Account with broker_accountID {broker_account_id} not found in database.",
            }), 404

        account_config = ACCOUNTS.get(account_name)
        if not account_config:
            # If account not in loaded ACCOUNTS, reload accounts from API
            try:
                ACCOUNTS = load_accounts_from_api()
                ACCOUNT_NAME_TO_ID = {name: info.get("id") for name, info in ACCOUNTS.items() if info.get("id")}
                ACCOUNT_ID_TO_NAME = {info.get("id"): name for name, info in ACCOUNTS.items() if info.get("id")}
                account_config = ACCOUNTS.get(account_name)
            except Exception as e:
                logging.error(f"Failed to reload accounts: {e}")
            
            if not account_config:
                return jsonify({
                    "success": False,
                    "message": f"Account configuration not found for {account_name}. Please refresh bot configuration.",
                }), 404

        if not account_config.get("enabled", True):
            return jsonify({
                "success": True,
                "message": "Account is disabled",
                "account_name": account_name,
                "account_id": account_id,
                "skipped": True,
            }), 200

        try:
            api = CapitalComAPI(
                account_config["api_key"],
                account_config["identifier"],
                account_config["password"],
                account_config.get("demo", False),
                account_name=account_name,
                cst=account_config.get("cst"),
                security_token=account_config.get("x_security_token"),
                session_last_used_at=account_config.get("session_last_used_at"),
                account_id=account_config.get("id"),
                db_update_session_callback=db_update_account_session,
            )
            # Only sync account info (balances), no positions
            info = api.get_account_info(db_update_account_balance=db_update_account_balance)
            if not info:
                return jsonify({
                    "success": False,
                    "message": "Unable to fetch account info (login may have failed)",
                    "account_name": account_name,
                    "account_id": account_id,
                }), 502
            if info.get("balance") is not None:
                balance_value = info.get("balance")
                unrealized_pnl = info.get("unrealized_pnl") or info.get("profitLoss", 0.0)
                deposit_amount = info.get("deposit")
                equity_value = info.get("equity")
                if equity_value is None and deposit_amount is not None:
                    equity_value = float(deposit_amount) + float(unrealized_pnl)
                # Extract broker_accountID from primaryAccount
                primary_account = info.get("primaryAccount", {})
                broker_account_id_from_api = primary_account.get("accountId") if primary_account else None
                db_update_account_balance(
                    account_name,
                    balance=balance_value,
                    unrealized_pnl=unrealized_pnl,
                    equity=equity_value,
                    deposit_amount=deposit_amount if deposit_amount is not None else None,
                    broker_accountID=broker_account_id_from_api
                )
            
            return jsonify({
                "success": True,
                "message": "Balance sync completed successfully",
                "account_name": account_name,
                "account_id": account_id,
            }), 200
            
        except Exception as e:
            logging.error(f"[{account_name}] ❌ Balance sync error: {e}")
            return jsonify({
                "success": False,
                "message": str(e),
                "account_name": account_name,
                "account_id": account_id,
            }), 500

    except requests.exceptions.RequestException as exc:
        logging.error(f"[API] ❌ Failed to fetch accounts for broker_accountID lookup: {exc}")
        return jsonify({
            "success": False,
            "message": f"Failed to lookup account: {exc}",
        }), 500
    except Exception as exc:
        logging.error(f"[API] ❌ Unexpected error syncing balance by broker_accountID: {exc}")
        return jsonify({
            "success": False,
            "message": f"Unexpected error: {exc}",
        }), 500


@app.route("/admin/webhook/status", methods=["GET"])
def http_webhook_status():
    """Get current webhook enabled/disabled state."""
    return jsonify({
        "success": True,
        "enabled": WEBHOOK_ENABLED,
    }), 200


@app.route("/admin/webhook/toggle", methods=["POST"])
def http_toggle_webhook():
    """Toggle webhook enabled/disabled state."""
    global WEBHOOK_ENABLED
    
    try:
        data = request.get_json(silent=True) or {}
        enabled = data.get("enabled", True)
        
        if not isinstance(enabled, bool):
            return jsonify({
                "success": False,
                "message": "enabled must be a boolean",
            }), 400
        
        WEBHOOK_ENABLED = enabled
        logging.info(f"🔧 Webhook {'enabled' if enabled else 'disabled'}")
        
        return jsonify({
            "success": True,
            "message": f"Webhook {'enabled' if enabled else 'disabled'} successfully",
            "enabled": WEBHOOK_ENABLED,
        }), 200
    except Exception as e:
        logging.error(f"❌ Failed to toggle webhook: {e}")
        return jsonify({
            "success": False,
            "message": f"Failed to toggle webhook: {str(e)}",
        }), 500


@app.route("/admin/deposits/refresh", methods=["POST"])
def http_refresh_deposits():
    """Refresh deposit balances for all accounts."""
    if not CAPITAL_API_ENABLED:
        return jsonify({
            "success": False,
            "message": "Capital.com API is disabled; deposit refresh unavailable.",
        }), 503
    
    try:
        results = []
        overall_success = True
        
        for account_name, account_config in ACCOUNTS.items():
            try:
                if not account_config.get("enabled", True):
                    results.append({
                        "account_name": account_name,
                        "success": True,
                        "skipped": True,
                        "message": "Account disabled",
                    })
                    continue
                
                api = CapitalComAPI(
                    account_config["api_key"],
                    account_config["identifier"],
                    account_config["password"],
                    account_config.get("demo", False),
                    account_name=account_name,
                    cst=account_config.get("cst"),
                    security_token=account_config.get("x_security_token"),
                    session_last_used_at=account_config.get("session_last_used_at"),
                    account_id=account_config.get("id"),
                    db_update_session_callback=db_update_account_session,
                )
                info = api.get_account_info()
                if not info:
                    results.append({
                        "account_name": account_name,
                        "success": False,
                        "message": "Unable to fetch account info (login may have failed)",
                    })
                    overall_success = False
                    continue
                if info and info.get("deposit") is not None:
                    deposit_amount = info.get("deposit")
                    # Extract broker_accountID and currency from primaryAccount
                    primary_account = info.get("primaryAccount", {})
                    broker_account_id = primary_account.get("accountId") if primary_account else None
                    currency_value = primary_account.get("currency") if primary_account else info.get("currency")
                    db_update_account_balance(
                        account_name,
                        deposit_amount=deposit_amount,
                        broker_accountID=broker_account_id,
                        currency_type=currency_value  # Pass currency from Capital.com API
                    )
                    results.append({
                        "account_name": account_name,
                        "success": True,
                        "deposit_amount": deposit_amount,
                    })
                else:
                    results.append({
                        "account_name": account_name,
                        "success": False,
                        "message": "No deposit data available",
                    })
                    overall_success = False
                    
            except Exception as e:
                logging.error(f"[{account_name}] ❌ Deposit refresh error: {e}")
                results.append({
                    "account_name": account_name,
                    "success": False,
                    "message": str(e),
                })
                overall_success = False
        
        if overall_success:
            return jsonify({
                "success": True,
                "message": "Deposit balances refreshed successfully",
                "accounts": results,
            }), 200
        
        return jsonify({
            "success": False,
            "message": "One or more accounts failed to refresh deposits",
            "accounts": results,
        }), 207
    except Exception as e:
        logging.error(f"❌ Deposit refresh error: {e}")
        return jsonify({
            "success": False,
            "message": f"Deposit refresh failed: {str(e)}",
        }), 500


# ============================================================================
# WEBHOOK
# ============================================================================
def clean_webhook_action(raw_action: str) -> str:
    """
    Normalize incoming webhook action strings to canonical form.
    Long Exit -> EXIT_LONG, Short Exit -> EXIT_SHORT, Long -> BUY, Short -> SELL.
    """
    if not raw_action:
        return ""
    s = raw_action.strip()
    lower = s.lower()
    # Check multi-word forms first to avoid partial matches
    if lower == "long exit":
        return "EXIT_LONG"
    if lower == "short exit":
        return "EXIT_SHORT"
    if lower == "long":
        return "BUY"
    if lower == "short":
        return "SELL"
    return s.upper()


def _process_webhook_background(
    action: str,
    ticker: str,
    price_value: Any,
    is_demo_only: bool,
    strategy: Optional[str],
    explicit_strategy_from_payload: Optional[str],
) -> dict:
    """
    Execute one webhook job (fan-out to all enabled accounts) and return a summary dict.
    Called directly by the single _webhook_worker thread — no longer spawned as a bare Thread.
    explicit_strategy_from_payload: only set when JSON contained a non-empty "strategy" field — used for global enable/disable policy.
    Returns: summary dict with keys action, ticker, strategy, accounts_executed, details, rate_limited.
    """
    global STRATEGY_ENABLED
    try:
        # Fresh read from DB on every signal so admin toggles apply without restarting Flask.
        STRATEGY_ENABLED = load_strategies_from_api(log_success=False)

        if explicit_strategy_from_payload and not is_strategy_globally_enabled(explicit_strategy_from_payload):
            logging.warning(
                f"🚫 Webhook skipped — strategy disabled globally: {explicit_strategy_from_payload!r} "
                f"(normalized={normalize_strategy_key_for_policy(explicit_strategy_from_payload)!r})"
            )
            return {
                "rate_limited": False,
                "accounts_executed": 0,
                "details": {},
                "skipped": "strategy_disabled_globally",
            }

        refresh_accounts_session_data()
        with state_lock:
            for account_name in ACCOUNTS:
                if account_name not in positions_state:
                    positions_state[account_name] = {}
                if account_name not in entry_prices:
                    entry_prices[account_name] = {}

        summary = {
            "action": action,
            "ticker": ticker,
            "strategy": strategy,
            "accounts_executed": 0,
            "details": {},
        }
        if price_value is not None:
            summary["price"] = price_value

        for account_name, account_config in ACCOUNTS.items():
            if not account_config.get("enabled", True):
                continue
            if account_config.get("has_overdue_billing"):
                logging.info(f"[{account_name}] Skipping - account has overdue billing")
                continue
            if is_demo_only and not account_config.get("demo", False):
                logging.info(f"[{account_name}] Skipping - type=demo, account is live")
                continue
            try:
                if action in ("BUY", "ADD"):
                    result = handle_add(account_name, account_config, ticker, price_value, strategy=strategy)
                elif action == "SELL":
                    result = handle_sell(account_name, account_config, ticker, price_value, strategy=strategy)
                elif action == "EXIT_LONG":
                    result = handle_exit(
                        account_name,
                        account_config,
                        ticker,
                        price_value,
                        direction_filter="BUY",
                        strategy=strategy,
                    )
                elif action in ("EXIT_SHORT",):
                    result = handle_exit(
                        account_name,
                        account_config,
                        ticker,
                        price_value,
                        direction_filter="SELL",
                        strategy=strategy,
                    )
                elif action == "EXIT":
                    result = handle_exit(
                        account_name,
                        account_config,
                        ticker,
                        price_value,
                        direction_filter=None,
                        strategy=strategy,
                    )
                else:
                    logging.warning(f"[{account_name}] ⚠️ Unknown action: {action}")
                    continue

                if result:
                    summary["details"][account_name] = result
                    # Count only real broker work (BUY/SELL/close). Skip rate limits and auth errors.
                    if not result.get("error"):
                        summary["accounts_executed"] += 1

            except Exception as e:
                logging.error(f"[{account_name}] ❌ Error: {e}")
                summary["details"][account_name] = {"error": str(e)}
            # Pace outbound Capital.com calls — avoids bursting rate limits
            # even when many accounts are enabled in a single signal fan-out.
            time.sleep(WEBHOOK_INTER_ACCOUNT_DELAY)

        # Credential / auth issues are not 429s — the rate-limit worker does not see them.
        # Log + email (once per account per failed webhook) when Capital rejects the API key (401) or
        # session (403) or returns invalid_api_key from trading_handler.
        for _acc, _d in (summary.get("details") or {}).items():
            if not isinstance(_d, dict):
                continue
            errc = _d.get("error")
            if errc == "invalid_api_key":
                evt = "invalid_api_key"
            elif errc == "login_failed" and _d.get("http_status") in (401, 403):
                evt = "login_failed"
            else:
                continue
            try:
                db_log_capital_api_event(
                    evt,
                    account_name=_acc,
                    ticker=ticker,
                    action=action,
                    http_status=_d.get("http_status") if _d.get("http_status") is not None else 401,
                    source="webhook_queue",
                    message=_d.get("message"),
                    send_email=True,
                )
            except Exception as ex:  # noqa: BLE001
                logging.warning(f"[QUEUE] log_capital_api_event auth: {ex}")

        summary["rate_limited"] = any(
            d.get("error") == "rate_limited" for d in summary["details"].values()
        )
        logging.info(f"Execution summary: {json.dumps(summary, indent=2)}")
        return summary
    except Exception as e:
        logging.error(f"❌ Webhook background processing error: {e}")
        return {"rate_limited": False, "accounts_executed": 0, "details": {}, "error": str(e)}


def _summarize_rate_limited_accounts(summary: Dict[str, Any]) -> Tuple[Optional[str], List[str]]:
    """Return (first_account_name, all_account_names) that returned rate_limited."""
    names: List[str] = []
    for acc_name, detail in (summary.get("details") or {}).items():
        if isinstance(detail, dict) and detail.get("error") == "rate_limited":
            names.append(acc_name)
    first = names[0] if names else None
    return first, names


def _webhook_worker() -> None:
    """
    Single daemon thread that processes jobs from _webhook_queue one at a time.
    Serialising all Capital.com fan-outs through this loop is the main defence
    against rate-limiting during burst windows.

    Job tuple shape:
        (action, ticker, price_value, is_demo_only, strategy,
         explicit_strategy_from_payload, requeue_depth, ready_at, episode_open)

    Rate-limit policy (immediate tail-requeue + cooldown, no quick retries):
    - When the run returns rate_limited=True AND accounts_executed==0:
        * If requeue_depth < WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES:
            stamp ready_at = now + WEBHOOK_RATE_LIMIT_COOLDOWN_SEC, depth += 1,
            and put_nowait at the tail. Worker proceeds to the next job
            immediately so unrelated alerts are not blocked.
            On the FIRST requeue of an episode (episode_open False), POST one
            row to capital_api_logs and email the admin recipients. Subsequent
            requeues of the same episode are silent (throttled).
        * Else (cap reached): CRITICAL drop log + a final "rate_limited_dropped"
            capital_api_logs row (no email — same episode).
    - When the cooled job reaches the front again, the worker sleeps the
      remainder of its cooldown before processing.
    - Partial success (rate_limited=True AND accounts_executed>0): log CRITICAL
      and never replay (would duplicate already-placed orders).
    """
    while True:
        job = _webhook_queue.get()
        try:
            (
                action,
                ticker,
                price_value,
                is_demo_only,
                strategy,
                explicit_strategy,
                requeue_depth,
                ready_at,
                episode_open,
            ) = job
        except ValueError:
            # Backwards-compat for any stale 7-tuple jobs left in flight.
            (
                action,
                ticker,
                price_value,
                is_demo_only,
                strategy,
                explicit_strategy,
                requeue_depth,
            ) = job
            ready_at = 0.0
            episode_open = False

        now_ts = time.time()
        wait_remaining = max(0.0, float(ready_at) - now_ts)
        if wait_remaining > 0:
            logging.info(
                f"[QUEUE] ⏳ Cooldown wait {wait_remaining:.1f}s before processing "
                f"action={action} ticker={ticker} requeue_depth={requeue_depth}"
            )
            time.sleep(wait_remaining)

        logging.info(
            f"[QUEUE] ▶ Processing job — action={action} ticker={ticker} "
            f"requeue_depth={requeue_depth} episode_open={episode_open} "
            f"queue_size={_webhook_queue.qsize()}"
        )

        summary = _process_webhook_background(
            action, ticker, price_value, is_demo_only, strategy, explicit_strategy
        )

        if not summary.get("rate_limited"):
            _webhook_queue.task_done()
            continue

        executed = summary.get("accounts_executed", 0)
        first_rl_account, rl_accounts = _summarize_rate_limited_accounts(summary)

        if executed > 0:
            logging.critical(
                f"[QUEUE] 🔴 Partial 429 — {executed} account(s) executed, others rate-limited. "
                f"Job NOT re-queued to avoid duplicate orders. "
                f"action={action} ticker={ticker} rate_limited_accounts={rl_accounts}"
            )
            try:
                db_log_capital_api_event(
                    "rate_limited_partial",
                    account_name=first_rl_account,
                    ticker=ticker,
                    action=action,
                    http_status=429,
                    source="webhook_queue",
                    message=(
                        f"Partial rate-limit: {executed} accounts executed, "
                        f"{len(rl_accounts)} rate-limited ({', '.join(rl_accounts)}). "
                        f"Job NOT re-queued to avoid duplicates."
                    ),
                    send_email=not episode_open,
                )
            except Exception as exc:  # noqa: BLE001
                logging.warning(f"[QUEUE] Failed logging partial 429 event: {exc}")
            _webhook_queue.task_done()
            continue

        if requeue_depth < WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES:
            new_depth = requeue_depth + 1
            new_ready_at = time.time() + WEBHOOK_RATE_LIMIT_COOLDOWN_SEC
            logging.warning(
                f"[QUEUE] 🔁 Rate-limited — tail requeue depth={new_depth}/"
                f"{WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES} cooldown={WEBHOOK_RATE_LIMIT_COOLDOWN_SEC}s "
                f"action={action} ticker={ticker} accounts={rl_accounts}"
            )
            try:
                _webhook_queue.put_nowait(
                    (
                        action,
                        ticker,
                        price_value,
                        is_demo_only,
                        strategy,
                        explicit_strategy,
                        new_depth,
                        new_ready_at,
                        True,
                    )
                )
                if not episode_open:
                    try:
                        db_log_capital_api_event(
                            "rate_limited",
                            account_name=first_rl_account,
                            ticker=ticker,
                            action=action,
                            http_status=429,
                            source="webhook_queue",
                            message=(
                                f"Capital.com rate-limited (0 accounts executed). "
                                f"Affected accounts: {', '.join(rl_accounts) or '-'}. "
                                f"Job tail-requeued with {WEBHOOK_RATE_LIMIT_COOLDOWN_SEC}s cooldown "
                                f"(depth {new_depth}/{WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES})."
                            ),
                            send_email=True,
                        )
                    except Exception as exc:  # noqa: BLE001
                        logging.warning(f"[QUEUE] Failed logging rate_limited event: {exc}")
            except queue.Full:
                logging.critical(
                    f"[QUEUE] 🔴 Queue full — cannot requeue job. Dropping. "
                    f"action={action} ticker={ticker}"
                )
                try:
                    db_log_capital_api_event(
                        "rate_limited_dropped",
                        account_name=first_rl_account,
                        ticker=ticker,
                        action=action,
                        http_status=429,
                        source="webhook_queue",
                        message=(
                            f"Queue full — could not requeue rate-limited job at depth {requeue_depth}. "
                            f"Affected accounts: {', '.join(rl_accounts) or '-'}."
                        ),
                        send_email=not episode_open,
                    )
                except Exception as exc:  # noqa: BLE001
                    logging.warning(f"[QUEUE] Failed logging dropped event (queue full): {exc}")
        else:
            logging.critical(
                f"[QUEUE] 🔴 Max requeue depth ({WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES}) reached. "
                f"Dropping job. action={action} ticker={ticker} accounts={rl_accounts}"
            )
            try:
                db_log_capital_api_event(
                    "rate_limited_dropped",
                    account_name=first_rl_account,
                    ticker=ticker,
                    action=action,
                    http_status=429,
                    source="webhook_queue",
                    message=(
                        f"Dropped after {WEBHOOK_RATE_LIMIT_MAX_END_REQUEUES} cooldown requeues. "
                        f"Affected accounts: {', '.join(rl_accounts) or '-'}."
                    ),
                    send_email=False,
                )
            except Exception as exc:  # noqa: BLE001
                logging.warning(f"[QUEUE] Failed logging dropped event: {exc}")

        _webhook_queue.task_done()


@app.route("/webhook", methods=["POST"])
def webhook():
    global WEBHOOK_ENABLED
    
    if not WEBHOOK_ENABLED:
        logging.warning("🚫 Webhook is disabled")
        return jsonify({"error": "Webhook is disabled"}), 503
    try:
        data = request.json or {}
        logging.info("=" * 80)
        logging.info("📥 WEBHOOK RECEIVED FROM TRADINGVIEW")
        logging.info(json.dumps(data, indent=2))
        logging.info("=" * 80)

        incoming_secret = str((data.get("secret")) or "").strip()
        if not data or not incoming_secret or incoming_secret != WEBHOOK_SECRET:
            logging.warning("❌ Invalid secret or empty data")
            return jsonify({"error": "Unauthorized"}), 403

        action = clean_webhook_action(str(data.get("action", "")).strip())
        ticker = str(data.get("symbol") or data.get("ticker") or "").upper()
        is_demo_only = str(data.get("type", "")).strip().lower() == "demo"
        price_raw = data.get("price", data.get("close"))

        explicit_strategy_from_payload: Optional[str] = None
        if "strategy" in data and data.get("strategy") is not None:
            _rs = str(data.get("strategy")).strip()
            if _rs:
                explicit_strategy_from_payload = _rs

        strategy = explicit_strategy_from_payload

        # Default strategy for exit actions when none is provided by TradingView.
        if not strategy:
            if action in ("EXIT_LONG", "EXIT_SHORT", "EXIT"):
                strategy = action
            else:
                strategy = "SineguAlerts"

        if not action or not ticker:
            logging.warning("❌ Missing action or ticker")
            return jsonify({"error": "Missing action or ticker"}), 400

        price_value = None
        if price_raw is not None:
            try:
                price_value = float(price_raw)
            except (ValueError, TypeError):
                logging.warning(f"⚠️ Invalid price value '{price_raw}' - continuing without price")
                price_value = None

        # Enqueue for the single worker thread. Returns 200 immediately so TradingView
        # does not time out. Returns 503 if the queue is full (back-pressure signal).
        job = (
            action,
            ticker,
            price_value,
            is_demo_only,
            strategy,
            explicit_strategy_from_payload,
            0,           # requeue_depth
            0.0,         # ready_at (no cooldown for fresh jobs)
            False,       # episode_open
        )
        try:
            _webhook_queue.put_nowait(job)
        except queue.Full:
            logging.error(
                f"❌ Webhook queue full ({WEBHOOK_QUEUE_MAXSIZE} jobs pending) — "
                f"returning 503 for action={action} ticker={ticker}"
            )
            return jsonify({
                "error": "Server busy — webhook queue full, try again shortly",
                "queue_size": _webhook_queue.qsize(),
            }), 503

        return jsonify({
            "accepted": True,
            "message": "Webhook queued for processing",
            "action": action,
            "ticker": ticker,
            "queue_size": _webhook_queue.qsize(),
        }), 200

    except Exception as e:
        logging.error(f"❌ Webhook error: {e}")
        return jsonify({"error": str(e)}), 500


# ============================================================================
# Startup sync & Main
# ============================================================================
def startup_sync():
    if not CAPITAL_API_ENABLED:
        logging.info("⏭️ Capital API disabled — skipping startup sync")
        return
    
    logging.info("🔄 Starting startup sync (positions: incremental sync per account, no global clear)...")

    for account_name, account_config in ACCOUNTS.items():
        try:
            if not account_config.get("enabled", True):
                logging.info(f"[{account_name}] ⏭️ Disabled at startup")
                continue

            api = CapitalComAPI(
                account_config["api_key"],
                account_config["identifier"],
                account_config["password"],
                account_config.get("demo", False),
                account_name=account_name,
                cst=account_config.get("cst"),
                security_token=account_config.get("x_security_token"),
                session_last_used_at=account_config.get("session_last_used_at"),
                account_id=account_config.get("id"),
                db_update_session_callback=db_update_account_session,
            )
            info = api.get_account_info(db_update_account_balance=db_update_account_balance)
            if not info:
                logging.error(f"[{account_name}] ❌ Unable to fetch account info during startup sync")
                continue
            if info and info.get("balance") is not None:
                balance_value = info.get("balance")
                unrealized_pnl = info.get("unrealized_pnl") or info.get("profitLoss", 0.0)
                deposit_amount = info.get("deposit")
                equity_value = info.get("equity")
                if equity_value is None and deposit_amount is not None:
                    equity_value = float(deposit_amount) + float(unrealized_pnl)
                # Extract broker_accountID from primaryAccount
                primary_account = info.get("primaryAccount", {})
                broker_account_id = primary_account.get("accountId") if primary_account else None
                db_update_account_balance(
                    account_name,
                    balance=balance_value,
                    unrealized_pnl=unrealized_pnl,
                    equity=equity_value,
                    deposit_amount=deposit_amount if deposit_amount is not None else None,
                    broker_accountID=broker_account_id
                )

            positions = api.get_positions()
            if len(positions) == 0:
                logging.info(
                    f"[{account_name}] Capital.com returned 0 positions — skipping DB position sync "
                    f"(same policy as fetch_active_positions; avoids wipe on empty API response)"
                )
                continue

            positions_by_asset = {}
            for p in positions:
                epic = p.get("market", {}).get("epic", "UNKNOWN")
                # Normalize epic to ticker: "GBP-JPY" -> "GBPJPY", "TAO-USD" -> "TAOUSD"
                ticker = epic.replace("-", "").upper() if "-" in epic else epic
                
                # Extract entry price from position (nested under 'position' in Capital.com API)
                pos_node = p.get("position", {}) or {}
                entry_price = (
                    pos_node.get("openLevel")
                    or pos_node.get("level")
                    or pos_node.get("entryLevel")
                    or p.get("openLevel")
                    or p.get("level")
                    or p.get("entryLevel")
                    or 0.0
                )
                if isinstance(entry_price, (int, float)):
                    entry_price = float(entry_price)
                else:
                    entry_price = 0.0
                
                # Extract individual unrealized PnL from position.upl
                position_pnl = pos_node.get("upl") or 0.0
                if isinstance(position_pnl, (int, float)):
                    position_pnl = float(position_pnl)
                else:
                    position_pnl = 0.0
                
                # Initialize ticker if not exists
                if ticker not in positions_by_asset:
                    positions_by_asset[ticker] = {"count": 0, "prices": [], "pnls": [], "deal_ids": []}
                
                positions_by_asset[ticker]["count"] += 1
                positions_by_asset[ticker]["prices"].append(entry_price)
                positions_by_asset[ticker]["pnls"].append(position_pnl)
                positions_by_asset[ticker]["deal_ids"].append(api.resolve_open_position_deal_id(p))
            
            # Convert to old format for state (backward compatibility)
            state_positions = {ticker: data["count"] for ticker, data in positions_by_asset.items()}
            
            with state_lock:
                positions_state[account_name] = state_positions.copy()

            db_replace_positions(account_name, positions_by_asset)

            logging.info(f"[{account_name}] ✅ Auto-sync complete ({len(positions)} positions)")

        except Exception as e:
            logging.error(f"[{account_name}] ❌ Startup sync error: {e}")

def startup_message():
    enabled_accounts = sum(1 for acc in ACCOUNTS.values() if acc.get("enabled", True))
    master_config = ACCOUNTS.get("master")
    master_balance = 0.0
    master_available = 0.0
    master_positions = 0

    if master_config and master_config.get("enabled", True) and CAPITAL_API_ENABLED:
        try:
            api = CapitalComAPI(
                master_config["api_key"],
                master_config["identifier"],
                master_config["password"],
                master_config.get("demo", False),
                cst=master_config.get("cst"),
                security_token=master_config.get("x_security_token"),
                session_last_used_at=master_config.get("session_last_used_at"),
                account_id=master_config.get("id"),
                db_update_session_callback=db_update_account_session,
            )
            account_info = api.get_account_info()
            if account_info:
                master_balance = account_info.get("balance", 0.0)
                master_available = account_info.get("available", 0.0)
                master_positions = len(api.get_positions())
        except Exception as e:
            logging.error(f"❌ Error getting master info for startup: {e}")
    else:
        master_balance = DEFAULT_CAPITAL
        master_available = DEFAULT_CAPITAL
        state = positions_state.get("master", {})
        master_positions = sum(1 for count in state.values() if count > 0)

    msg = (
        f"🟢 <b>BOT STARTED</b>\n\n"
        f"🤖 Version: {VERSION}\n"
        f"📊 Assets: {len(BASE_SIZES)}\n"
        f"🔗 Connected accounts: {enabled_accounts}\n"
        f"✅ <b>FIXED SIZE MODE</b>\n"
        f"🔄 <b>Auto-Sync: Enabled</b>\n\n"
        f"━━━━━━━━━━━━━━━━━━\n"
        f"🏦 <b>MASTER ACCOUNT</b>\n"
        f"💰 Balance: ${master_balance:,.2f}\n"
        f"💵 Available: ${master_available:,.2f}\n"
        f"📊 Open Positions: {master_positions}"
    )

    if not CAPITAL_API_ENABLED:
        msg += "\n\n<code>Mock mode: Capital.com API disabled</code>"

    with state_lock:
        master_state = positions_state.get("master", {})
        if master_state:
            msg += f"\n\n<b>Active Pyramids:</b>"
            for ticker, count in sorted(master_state.items()):
                max_inc = MAX_INCREMENTS.get(ticker, MAX_INCREMENTS_DEFAULT)
                progress = "🟢"*min(count, max_inc) + "⚪"*max(0, max_inc - count)
                msg += f"\n  • {ticker}: {count}/{max_inc} {progress}"

    msg += f"\n\n⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
    tg_send(msg, chat_id=AUTHORIZED_USER_ID)

# ============================================================================
# Main entry
# ============================================================================
if __name__ == "__main__":
    logging.info("=" * 80)
    logging.info(f"🚀 STARTING SineguAlerts v{VERSION}")
    logging.info("=" * 80)

    # Note: Position sync moved to fetch_activePositions.py (runs in separate process)
    # Note: Reports removed - using React dashboard instead
    # Scheduler available for future scheduled tasks if needed

    Thread(target=_webhook_worker, daemon=True).start()
    logging.info("✅ Webhook queue worker started")

    Thread(target=telegram_polling_loop, daemon=True).start()
    logging.info("✅ Telegram polling started")

    # Startup message
    startup_message()

    # Flask
    app.run(host="0.0.0.0", port=5000, debug=False)


@app.route("/api/user/account_data", methods=["GET", "OPTIONS"])
def http_get_user_account_data():
    """
    Get account data for a user by uni_id.
    Returns balance, equity, PnL, etc. for real-time frontend updates.
    Query params: uni_id (required)
    """
    # Handle CORS preflight
    if request.method == "OPTIONS":
        response = jsonify({})
        response.headers.add('Access-Control-Allow-Origin', '*')
        response.headers.add('Access-Control-Allow-Headers', 'Content-Type')
        response.headers.add('Access-Control-Allow-Methods', 'GET, OPTIONS')
        return response
    
    uni_id = request.args.get("uni_id")
    if not uni_id:
        return jsonify({
            "success": False,
            "error": "Missing required parameter: uni_id"
        }), 400
    
    try:
        # Get accounts from database via PHP API
        url = f"{API_BASE_URL}/accounts_list.php"
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        data = resp.json()
        
        if not data.get("success") or not isinstance(data.get("accounts"), list):
            return jsonify({
                "success": False,
                "error": "Failed to fetch accounts from database"
            }), 500
        
        # Filter accounts by uni_id
        user_accounts = [acc for acc in data.get("accounts", []) if acc.get("uni_id") == uni_id]
        
        if not user_accounts:
            return jsonify({
                "success": True,
                "accounts": [],
                "totals": {
                    "balance": 0.0,
                    "deposit_amount": 0.0,
                    "initial_deposit": 0.0,
                    "unrealized_pnl": 0.0,
                    "realized_pnl": 0.0,
                    "equity": 0.0,
                    "currency_type": "USD"
                }
            }), 200
        
        # Calculate totals across all user accounts
        total_balance = 0.0
        total_deposit_amount = 0.0
        total_initial_deposit = 0.0
        total_unrealized_pnl = 0.0
        total_realized_pnl = 0.0
        total_equity = 0.0
        currency_type = "USD"
        
        for account in user_accounts:
            total_balance += float(account.get("balance", 0) or 0)
            total_deposit_amount += float(account.get("deposit_amount", 0) or 0)
            total_initial_deposit += float(account.get("initial_deposit", account.get("deposit_amount", 0)) or 0)
            total_unrealized_pnl += float(account.get("unrealized_pnl", 0) or 0)
            total_realized_pnl += float(account.get("realized_pnl", 0) or 0)
            total_equity += float(account.get("equity", 0) or 0)
            if not currency_type or currency_type == "USD":
                currency_type = account.get("currency_type", "USD")
        
        return jsonify({
            "success": True,
            "accounts": user_accounts,
            "totals": {
                "balance": total_balance,
                "deposit_amount": total_deposit_amount,
                "initial_deposit": total_initial_deposit,
                "unrealized_pnl": total_unrealized_pnl,
                "realized_pnl": total_realized_pnl,
                "equity": total_equity,
                "currency_type": currency_type
            },
            "timestamp": datetime.now().isoformat()
        }), 200
        
    except Exception as exc:
        logging.error(f"❌ Error fetching user account data: {exc}")
        return jsonify({
            "success": False,
            "error": str(exc)
        }), 500


def notify_sse_clients(uni_id: str, data: Dict[str, Any]):
    """
    Notify all SSE clients for a given uni_id about balance updates.
    Called when database balance is updated.
    """
    with sse_lock:
        if uni_id in sse_clients:
            message = f"data: {json.dumps(data)}\n\n"
            # Send to all clients for this uni_id
            clients_to_remove = []
            for client_queue in sse_clients[uni_id]:
                try:
                    client_queue.put(message, timeout=0.1)
                except queue.Full:
                    # Client queue is full, remove it
                    clients_to_remove.append(client_queue)
                except Exception as exc:
                    logging.debug(f"Error notifying SSE client: {exc}")
                    clients_to_remove.append(client_queue)
            
            # Remove dead clients
            for dead_client in clients_to_remove:
                if uni_id in sse_clients and dead_client in sse_clients[uni_id]:
                    sse_clients[uni_id].remove(dead_client)


@app.route("/api/user/balance_stream", methods=["GET"])
def http_balance_stream():
    """
    Server-Sent Events (SSE) endpoint for real-time balance updates.
    Query params: uni_id (required)
    
    Clients connect to this endpoint and receive balance updates whenever
    the database is updated by fetch_balances.py or other balance refresh operations.
    """
    uni_id = request.args.get("uni_id")
    if not uni_id:
        return jsonify({
            "success": False,
            "error": "Missing required parameter: uni_id"
        }), 400
    
    def event_stream():
        """Generate SSE events for this client."""
        client_queue = queue.Queue(maxsize=10)
        
        # Register this client
        with sse_lock:
            if uni_id not in sse_clients:
                sse_clients[uni_id] = []
            sse_clients[uni_id].append(client_queue)
            logging.info(f"📡 SSE client connected for uni_id: {uni_id} (total clients: {len(sse_clients[uni_id])})")
        
        try:
            # Send initial connection message
            yield f"data: {json.dumps({'type': 'connected', 'uni_id': uni_id})}\n\n"
            
            # Keep connection alive and send updates
            while True:
                try:
                    # Wait for message with timeout to send keepalive
                    message = client_queue.get(timeout=30)
                    yield message
                except queue.Empty:
                    # Send keepalive ping
                    yield ": keepalive\n\n"
                except Exception as exc:
                    logging.error(f"Error in SSE stream for {uni_id}: {exc}")
                    break
        finally:
            # Unregister client on disconnect
            with sse_lock:
                if uni_id in sse_clients and client_queue in sse_clients[uni_id]:
                    sse_clients[uni_id].remove(client_queue)
                    logging.info(f"📡 SSE client disconnected for uni_id: {uni_id} (remaining clients: {len(sse_clients.get(uni_id, []))})")
    
    response = Response(
        stream_with_context(event_stream()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",  # Disable nginx buffering
            "Connection": "keep-alive",
        }
    )
    # Add CORS headers for SSE
    response.headers.add('Access-Control-Allow-Origin', '*')
    response.headers.add('Access-Control-Allow-Headers', 'Content-Type')
    return response
