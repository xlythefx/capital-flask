#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fetch Balances from Capital.com API
Continuously fetches account balances for all accounts and updates the database.
Runs in an infinite loop; interval from config (default 3 minutes).

This script keeps account balances up-to-date in the database, which the frontend
can then poll or receive via webhook for real-time updates.
"""

import os
import logging
import time
from typing import Dict, Any

import requests
from .capital_api import CapitalComAPI
from .capital_api_logs_client import post_capital_api_log

from .config import API_BASE_URL, BALANCE_LOOP_INTERVAL, ACCOUNTS_API_BACKOFF

BASE_DIR = os.path.expanduser("~/Desktop/SineguAuto")
LOG_FILE = os.path.join(BASE_DIR, "fetch_balances.log")
LOOP_INTERVAL = BALANCE_LOOP_INTERVAL  # seconds

# Ensure log directory exists
os.makedirs(BASE_DIR, exist_ok=True)

# Setup logging
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(name)s] %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)

logger = logging.getLogger("fetch_balances")


def load_accounts_from_api() -> Dict[str, Dict[str, Any]]:
    """
    Load all accounts from the database via PHP API.
    Returns a dictionary mapping account_name to account config.
    """
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.critical(f"❌ Unable to load accounts from API ({url}): {exc}")
        return {}

    accounts = {}
    for user in payload.get("users", []):
        name = user.get("name")
        if not name:
            continue
        accounts[name] = {
            "id": user.get("id"),
            "api_key": user.get("api_key"),
            "identifier": user.get("email"),
            "password": user.get("password"),
            "demo": bool(user.get("demo")),
            "enabled": bool(user.get("enabled", 1)),
            "broker_accountID": user.get("broker_accountID"),
            "uni_id": user.get("uni_id"),
            "cst": user.get("cst"),
            "x_security_token": user.get("x_security_token"),
            "session_last_used_at": user.get("session_last_used_at"),
        }

    if not accounts:
        logger.warning("⚠️ No accounts returned by API")
        return {}

    logger.info(f"✅ Loaded {len(accounts)} accounts from API")
    return accounts


# Cache accounts to avoid repeated API calls
_accounts_cache = {}
_accounts_cache_time = 0
_accounts_cache_ttl = 60  # Cache for 60 seconds

def get_account_info_cached(account_name: str) -> Dict[str, Any]:
    """Get account info from cache or load from API if cache expired."""
    global _accounts_cache, _accounts_cache_time
    
    current_time = time.time()
    if current_time - _accounts_cache_time > _accounts_cache_ttl or account_name not in _accounts_cache:
        _accounts_cache = load_accounts_from_api()
        _accounts_cache_time = current_time
    
    return _accounts_cache.get(account_name, {})


def db_update_account_session(account_id, cst: str, x_security_token: str) -> None:
    """Persist session tokens to DB after re-login (for session reuse)."""
    url = f"{API_BASE_URL}/flask/update_account_session.php"
    try:
        resp = requests.post(url, json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token}, timeout=10)
        if resp.ok and resp.json().get("success"):
            logger.debug(f"[API] Session updated for account_id={account_id}")
    except Exception as exc:
        logger.warning(f"[API] Failed to update session for account_id={account_id}: {exc}")


def db_update_account_balance(account_name, balance=None, unrealized_pnl=None, 
                               equity=None, deposit_amount=None, broker_accountID=None, currency_type=None):
    """
    Update account balance in database via PHP API.
    This is passed as a callback to CapitalComAPI.get_account_info()
    
    NOTE: realized_pnl is NOT updated here - it's always calculated from trades table (SUM of pnl column)
    Never use realized_pnl as fallback - always calculate from trades table
    
    currency_type: Currency from Capital.com API (e.g., "EURd", "USD") - formatting handled in PHP backend
    """
    # Use cached accounts to avoid recursion
    account_config = get_account_info_cached(account_name)
    account_id = account_config.get("id")
    account_email = account_config.get("identifier")
    
    if not account_id and not account_email:
        logger.warning(f"[{account_name}] Skipping balance update: missing account_id/email in cache")
        return
    
    payload = {}
    if account_id:
        payload["account_id"] = account_id
    else:
        payload["email"] = account_email
    
    # Always send at least one balance field so the DB row gets updated (use 0 if not provided)
    payload["balance"] = float(balance) if balance is not None else 0.0
    if unrealized_pnl is not None:
        payload["unrealized_pnl"] = float(unrealized_pnl)
    else:
        payload["unrealized_pnl"] = 0.0
    if equity is not None:
        payload["equity"] = float(equity)
    elif deposit_amount is not None and unrealized_pnl is not None:
        payload["equity"] = float(deposit_amount) + float(unrealized_pnl)
    else:
        payload["equity"] = payload["balance"]  # fallback
    if deposit_amount is not None:
        payload["deposit_amount"] = float(deposit_amount)
    else:
        payload["deposit_amount"] = 0.0
    if broker_accountID is not None:
        payload["broker_accountID"] = str(broker_accountID)
    if currency_type is not None:
        payload["currency_type"] = str(currency_type)
    
    try:
        url = f"{API_BASE_URL}/flask/update_account_balance.php"
        logger.info(f"[{account_name}] Updating DB balance: account_id={account_id}, balance={payload.get('balance')}, equity={payload.get('equity')}")
        resp = requests.post(url, json=payload, timeout=10)
        resp.raise_for_status()
        
        response_text = resp.text.strip()
        if not response_text:
            logger.warning(f"[{account_name}] ⚠️ Empty response from update_account_balance.php")
            return
        
        try:
            result = resp.json()
        except ValueError as json_err:
            logger.error(
                f"[{account_name}] ❌ Invalid JSON from update_account_balance.php: {json_err}\n"
                f"Response (first 500 chars): {response_text[:500]}"
            )
            return
        
        if result.get("success"):
            logger.info(f"[{account_name}] ✅ Balance row updated in database")
        else:
            logger.warning(f"[{account_name}] ⚠️ Balance update failed: {result.get('error', 'Unknown error')}")
    except requests.exceptions.RequestException as exc:
        logger.error(f"[{account_name}] ❌ Network error updating balance: {exc}")
    except Exception as exc:
        logger.error(f"[{account_name}] ❌ Error updating balance: {exc}", exc_info=True)


def refresh_account_balance(account_name: str, account_config: Dict[str, Any]) -> bool:
    """
    Refresh balance for a single account from Capital.com API.
    Returns True if successful, False otherwise.
    """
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
            session_retry_on_429=False,
        )
        info = api.get_account_info(db_update_account_balance=db_update_account_balance)

        if not info:
            skip = api.should_skip_background_fetch()
            if skip:
                logger.warning(
                    "[%s] Skipping balance refresh — %s (HTTP %s)",
                    account_name,
                    skip,
                    api._last_login_status_code or api._last_capital_http_status,
                )
                post_capital_api_log(
                    skip,
                    account_id=account_config.get("id"),
                    account_name=account_name,
                    http_status=api._last_login_status_code or api._last_capital_http_status,
                    source="fetch_balances",
                    message=f"Balance refresh skipped: {skip}",
                    send_email=False,
                )
                return False
            logger.warning(f"[{account_name}] ⚠️ No account info returned from API")
            return False
        
        balance = info.get("balance")
        equity = info.get("equity")
        unrealized_pnl = info.get("unrealized_pnl", 0.0)
        deposit_amount = info.get("deposit")
        
        # Extract deposit_amount from info (it's already passed to db_update_account_balance callback)
        deposit_amount = info.get("deposit")
        
        logger.info(
            f"[{account_name}] ✅ Balance refreshed: balance={balance}, equity={equity}, "
            f"unrealized_pnl={unrealized_pnl}, deposit_amount={deposit_amount}"
        )
        return True
        
    except Exception as exc:
        logger.error(f"[{account_name}] ❌ Error refreshing balance: {exc}")
        return False


def main_loop():
    """
    Main loop that runs continuously, refreshing balances for all accounts.
    """
    logger.info("🚀 Starting balance fetcher (infinite loop, every 1 minute)")
    logger.info(f"📁 Log file: {LOG_FILE}")
    logger.info(f"🌐 API base URL: {API_BASE_URL}")
    logger.info(f"⏰ Refresh interval: {LOOP_INTERVAL} seconds")
    
    iteration = 0
    
    while True:
        try:
            iteration += 1
            logger.info(f"🔄 Iteration #{iteration} - Refreshing balances for all accounts...")
            
            # Load accounts (refresh on each iteration to get latest config)
            # This will also refresh the cache used by db_update_account_balance
            accounts = load_accounts_from_api()
            # Update cache
            global _accounts_cache, _accounts_cache_time
            _accounts_cache = accounts
            _accounts_cache_time = time.time()
            
            if not accounts:
                logger.warning("⚠️ No accounts found, backing off %ss before retry...", ACCOUNTS_API_BACKOFF)
                time.sleep(ACCOUNTS_API_BACKOFF)
                continue
            
            successful_refreshes = 0
            failed_refreshes = 0
            
            # Process each account
            for account_name, account_config in accounts.items():
                # Only process enabled accounts
                if not account_config.get("enabled", True):
                    logger.debug(f"[{account_name}] ⏭️ Account disabled, skipping")
                    continue
                
                success = refresh_account_balance(account_name, account_config)
                if success:
                    successful_refreshes += 1
                else:
                    failed_refreshes += 1
                
                # Small delay between accounts to avoid rate limiting
                time.sleep(0.5)
            
            logger.info(
                f"✅ Iteration #{iteration} complete: {successful_refreshes} successful, "
                f"{failed_refreshes} failed across all accounts"
            )
            
        except KeyboardInterrupt:
            logger.info("🛑 Received interrupt signal, shutting down gracefully...")
            break
        except Exception as exc:
            logger.error(f"❌ Error in main loop: {exc}", exc_info=True)
        
        # Wait before next iteration
        logger.debug(f"⏳ Waiting {LOOP_INTERVAL} seconds before next iteration...")
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    try:
        main_loop()
    except Exception as exc:
        logger.critical(f"💥 Fatal error: {exc}", exc_info=True)
        raise
