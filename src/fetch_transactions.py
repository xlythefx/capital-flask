#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fetch Transactions from Capital.com API
Continuously fetches transaction history for all accounts and inserts into capital_transactions table.
Runs in an infinite loop; interval from config (default 5 minutes).

Mode: Date Range - Fetches transactions from yesterday to today (2-day rolling window)
- Uses from_date and to_date parameters (YYYY-MM-DDTHH:MM:SS format)
- Catches all deposits, withdrawals, and other transactions
- Similar to the transactions branch but automated (no frontend button needed)
"""

import os
import json
import logging
import time
from datetime import datetime, timedelta
from typing import Dict, Any, Optional, List

import requests
from .capital_api import CapitalComAPI
from .capital_api_logs_client import post_capital_api_log

from .config import (
    API_BASE_URL,
    TRANSACTION_LOOP_INTERVAL,
    TRANSACTION_MAX_RETRIES,
    TRANSACTION_RETRY_DELAY,
    ACCOUNTS_API_BACKOFF,
)

BASE_DIR = os.path.expanduser("~/Desktop/SineguAuto")
LOG_FILE = os.path.join(BASE_DIR, "fetch_transactions.log")
LOOP_INTERVAL = TRANSACTION_LOOP_INTERVAL  # seconds
MAX_RETRIES = TRANSACTION_MAX_RETRIES  # Maximum retries for API calls
RETRY_DELAY = TRANSACTION_RETRY_DELAY  # Seconds to wait between retries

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

logger = logging.getLogger("fetch_transactions")


def load_accounts_from_api() -> Dict[str, Dict[str, Any]]:
    """
    Load all accounts from the database via PHP API.
    Returns a dictionary mapping account_name to account config.
    """
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    for attempt in range(MAX_RETRIES):
        try:
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            
            # Validate response is JSON
            try:
                payload = resp.json()
            except ValueError as json_err:
                logger.error(f"❌ Invalid JSON response from {url}: {json_err}")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return {}
            
            # Validate response structure
            if not isinstance(payload, dict):
                logger.error(f"❌ Unexpected response format from {url}: expected dict, got {type(payload)}")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return {}
            
            accounts = {}
            users = payload.get("users", [])
            if not isinstance(users, list):
                logger.error(f"❌ Invalid 'users' field in response: expected list, got {type(users)}")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return {}
            
            for user in users:
                if not isinstance(user, dict):
                    continue
                name = user.get("name")
                if not name:
                    continue
                
                # Debug: Log what fields are available if broker_accountID is missing
                broker_accountID = user.get("broker_accountID")
                if not broker_accountID:
                    logger.warning(
                        f"[{name}] ⚠️ broker_accountID not in API response from fetch_accounts.php. "
                        f"Available keys: {list(user.keys())}. "
                        f"Value will be None but script will continue."
                    )
                
                accounts[name] = {
                    "id": user.get("id"),
                    "api_key": user.get("api_key"),
                    "identifier": user.get("email"),
                    "password": user.get("password"),
                    "demo": bool(user.get("demo")),
                    "enabled": bool(user.get("enabled", 1)),
                    "broker_accountID": broker_accountID,  # May be None if not in response
                    "uni_id": user.get("uni_id"),
                    "cst": user.get("cst"),
                    "x_security_token": user.get("x_security_token"),
                    "session_last_used_at": user.get("session_last_used_at"),
                }
                
                # Log the loaded account config for debugging
                logger.debug(f"[{name}] Loaded account config: id={accounts[name]['id']}, broker_accountID={broker_accountID}")

            if not accounts:
                logger.warning("⚠️ No accounts returned by API")
                return {}

            logger.info(f"✅ Loaded {len(accounts)} accounts from API")
            return accounts
            
        except requests.exceptions.Timeout:
            logger.warning(f"⏱️ Timeout loading accounts (attempt {attempt + 1}/{MAX_RETRIES})")
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
        except requests.exceptions.RequestException as exc:
            logger.error(f"❌ Network error loading accounts (attempt {attempt + 1}/{MAX_RETRIES}): {exc}")
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
        except Exception as exc:
            logger.critical(f"❌ Unexpected error loading accounts (attempt {attempt + 1}/{MAX_RETRIES}): {exc}", exc_info=True)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
    
    logger.critical(f"❌ Failed to load accounts after {MAX_RETRIES} attempts")
    return {}


def db_update_account_session(account_id, cst: str, x_security_token: str) -> None:
    """Persist session tokens to DB after re-login (for session reuse)."""
    url = f"{API_BASE_URL}/flask/update_account_session.php"
    try:
        resp = requests.post(url, json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token}, timeout=10)
        if resp.ok and resp.json().get("success"):
            logger.debug(f"Session updated for account_id={account_id}")
    except Exception as exc:
        logger.warning(f"Failed to update session for account_id={account_id}: {exc}")


def check_transaction_exists(account_id: int, broker_reference: str) -> bool:
    """
    Check if a transaction already exists in the database by broker_reference.
    Returns False on error (fail-safe: assume doesn't exist to allow insertion).
    """
    try:
        url = f"{API_BASE_URL}/flask/check_transaction_exists.php"
        params = {
            "account_id": account_id,
            "broker_reference": broker_reference
        }
        resp = requests.get(url, params=params, timeout=5)
        if resp.status_code == 200:
            try:
                result = resp.json()
                return result.get("exists", False)
            except ValueError:
                logger.warning(f"⚠️ Invalid JSON response from check_transaction_exists.php")
                return False
        else:
            logger.debug(f"⚠️ check_transaction_exists returned status {resp.status_code}")
            return False
    except requests.exceptions.Timeout:
        logger.warning(f"⏱️ Timeout checking transaction existence for account_id={account_id}, broker_ref={broker_reference}")
        return False
    except Exception as exc:
        logger.debug(f"Error checking transaction existence: {exc}")
        return False


def insert_transaction(
    account_id: int,
    uni_id: Optional[str],
    transaction_type: str,
    amount: float,
    broker_reference: Optional[str],
    currency: Optional[str],
    balance_after: Optional[float] = None
) -> Optional[int]:
    """
    Insert a transaction into the capital_transactions table via PHP API.
    Returns transaction_id if successful, None otherwise.
    """
    payload = {
        "account_id": account_id,
        "type": transaction_type,
        "amount": float(amount),
    }
    
    if uni_id:
        payload["uni_id"] = uni_id
    if broker_reference:
        payload["broker_reference"] = str(broker_reference)
    if currency:
        payload["currency"] = currency
    if balance_after is not None:
        payload["balance_after"] = float(balance_after)
    
    for attempt in range(MAX_RETRIES):
        try:
            url = f"{API_BASE_URL}/flask/insert_transaction.php"
            resp = requests.post(url, json=payload, timeout=10)
            resp.raise_for_status()
            
            # Get response text first to debug
            response_text = resp.text.strip()
            
            if not response_text:
                logger.warning(f"⚠️ Empty response from insert_transaction.php (attempt {attempt + 1}/{MAX_RETRIES})")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return None
            
            try:
                result = resp.json()
            except ValueError as json_err:
                logger.error(
                    f"❌ Invalid JSON response from insert_transaction.php (attempt {attempt + 1}/{MAX_RETRIES}): {json_err}\n"
                    f"Response text (first 500 chars): {response_text[:500]}"
                )
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return None
            
            if result.get("success"):
                transaction_id = result.get("transaction_id")
                logger.debug(f"✅ Inserted transaction: type={transaction_type}, amount={amount}, broker_ref={broker_reference}")
                return transaction_id
            else:
                error_msg = result.get("error", "Unknown error")
                # Don't retry on business logic errors (e.g., duplicate)
                if "duplicate" in error_msg.lower() or "already exists" in error_msg.lower():
                    logger.debug(f"⏭️ Transaction already exists (skipping): {error_msg}")
                    return None
                logger.warning(f"⚠️ Failed to insert transaction (attempt {attempt + 1}/{MAX_RETRIES}): {error_msg}")
                if attempt < MAX_RETRIES - 1:
                    time.sleep(RETRY_DELAY)
                    continue
                return None
                
        except requests.exceptions.Timeout:
            logger.warning(f"⏱️ Timeout inserting transaction (attempt {attempt + 1}/{MAX_RETRIES})")
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
        except requests.exceptions.RequestException as exc:
            logger.error(f"❌ Network error inserting transaction (attempt {attempt + 1}/{MAX_RETRIES}): {exc}")
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
        except Exception as exc:
            logger.error(f"❌ Error inserting transaction (attempt {attempt + 1}/{MAX_RETRIES}): {exc}", exc_info=True)
            if attempt < MAX_RETRIES - 1:
                time.sleep(RETRY_DELAY)
                continue
    
    return None


def get_date_range_yesterday_to_today() -> tuple[str, str]:
    """
    Get date range from yesterday 00:00:00 to current time (UTC).
    Returns tuple of (from_date, to_date) in format YYYY-MM-DDTHH:MM:SS
    Note: to_date uses current time (not end of day) to avoid "invalid date range" errors
    """
    now = datetime.utcnow()
    # Use current time for to_date (API requires to_date <= current time)
    to_date = now.replace(microsecond=0).strftime("%Y-%m-%dT%H:%M:%S")
    # Yesterday at 00:00:00
    yesterday = (now - timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    from_date = yesterday.strftime("%Y-%m-%dT%H:%M:%S")
    
    return from_date, to_date


def process_account_transactions(account_name: str, account_config: Dict[str, Any]) -> Dict[str, int]:
    """
    Process transactions for a single account.
    Returns a dictionary with statistics: {'inserted': int, 'skipped': int, 'errors': int, 'total': int}
    
    Args:
        account_name: Account name
        account_config: Account configuration
    """
    stats = {
        'inserted': 0,
        'skipped': 0,
        'errors': 0,
        'total': 0
    }
    
    try:
        # Validate required config
        if not account_config.get("api_key") or not account_config.get("identifier") or not account_config.get("password"):
            logger.warning(f"[{account_name}] ⚠️ Missing required credentials (api_key, identifier, or password)")
            return stats
        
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
        # Fetch transactions using date range (yesterday to current time)
        # Only fetch DEPOSIT and WITHDRAWAL transaction types
        from_date, to_date = get_date_range_yesterday_to_today()
        logger.info(f"[{account_name}] ⏰ Fetching DEPOSIT and WITHDRAWAL transactions from {from_date} to {to_date}")
        
        all_transactions = []
        date_range_failed = False

        # Fetch DEPOSIT transactions (single attempt — no Capital-side retry loop).
        deposit_transactions = None
        try:
            deposit_transactions = api.get_transaction_history(
                from_date=from_date, to_date=to_date, transaction_type="DEPOSIT"
            )
            if deposit_transactions is None:
                date_range_failed = True
        except Exception as exc:
            logger.warning(f"[{account_name}] ⚠️ DEPOSIT fetch failed: {exc}")
            date_range_failed = True

        # Skip immediately if rate limited or invalid credentials.
        skip = api.should_skip_background_fetch()
        if skip:
            logger.warning(
                "[%s] Skipping transactions fetch — %s (HTTP %s)",
                account_name,
                skip,
                api._last_login_status_code or api._last_capital_http_status,
            )
            post_capital_api_log(
                skip,
                account_id=account_config.get("id"),
                account_name=account_name,
                http_status=api._last_login_status_code or api._last_capital_http_status,
                source="fetch_transactions",
                message=f"Transactions fetch skipped: {skip}",
                send_email=False,
            )
            return stats

        # Fetch WITHDRAWAL transactions.
        withdrawal_transactions = None
        try:
            withdrawal_transactions = api.get_transaction_history(
                from_date=from_date, to_date=to_date, transaction_type="WITHDRAWAL"
            )
            if withdrawal_transactions is None:
                date_range_failed = True
        except Exception as exc:
            logger.warning(f"[{account_name}] ⚠️ WITHDRAWAL fetch failed: {exc}")
            date_range_failed = True

        # Combine both transaction types
        if deposit_transactions:
            all_transactions.extend(deposit_transactions)
            logger.debug(f"[{account_name}] ✅ Fetched {len(deposit_transactions)} DEPOSIT transactions")
        if withdrawal_transactions:
            all_transactions.extend(withdrawal_transactions)
            logger.debug(f"[{account_name}] ✅ Fetched {len(withdrawal_transactions)} WITHDRAWAL transactions")

        # If date range failed, try fallback to lastPeriod (last 24 hours = 86400 seconds)
        if date_range_failed and len(all_transactions) == 0:
            logger.warning(
                f"[{account_name}] ⚠️ Date range failed, trying fallback with lastPeriod=86400 (last 24 hours)"
            )
            try:
                deposit_fallback = api.get_transaction_history(last_period=86400, transaction_type="DEPOSIT")
                if deposit_fallback:
                    all_transactions.extend(deposit_fallback)
                    logger.info(f"[{account_name}] ✅ Fallback DEPOSIT fetch succeeded: {len(deposit_fallback)} transactions")

                withdrawal_fallback = api.get_transaction_history(last_period=86400, transaction_type="WITHDRAWAL")
                if withdrawal_fallback:
                    all_transactions.extend(withdrawal_fallback)
                    logger.info(f"[{account_name}] ✅ Fallback WITHDRAWAL fetch succeeded: {len(withdrawal_fallback)} transactions")
            except Exception as exc:
                logger.error(f"[{account_name}] ❌ Fallback to lastPeriod also failed: {exc}")
        
        transactions = all_transactions if all_transactions else None
        
        if transactions is None or len(transactions) == 0:
            if date_range_failed:
                logger.warning(f"[{account_name}] ⚠️ Failed to fetch transactions - both date range and lastPeriod failed")
            else:
                logger.info(f"[{account_name}] ℹ️ No DEPOSIT or WITHDRAWAL transactions found")
            return stats
        
        if not transactions:
            logger.info(f"[{account_name}] ℹ️ API returned empty list - No transactions found from {from_date} to {to_date}")
            return stats
        
        logger.info(f"[{account_name}] ✅ API returned {len(transactions)} transactions from Capital.com")
        
        stats['total'] = len(transactions)
        account_id = account_config.get("id")
        uni_id = account_config.get("uni_id")
        broker_accountID = account_config.get("broker_accountID")
        
        if not account_id:
            logger.warning(f"[{account_name}] ⚠️ Missing account_id, skipping transaction insertion")
            return stats
        
        # Process each transaction (already normalized by get_transaction_history)
        for tx in transactions:
            try:
                if not isinstance(tx, dict):
                    logger.warning(f"[{account_name}] ⚠️ Skipping invalid transaction format: {type(tx)}")
                    stats['errors'] += 1
                    continue
                
                # Extract transaction data - already normalized by get_transaction_history
                # Normalized format: type, amount, date, reference, currency, balance_after, cashTransaction
                tx_type = tx.get("type", "").upper()
                
                # Get amount from normalized field
                try:
                    amount = float(tx.get("amount", 0))
                except (ValueError, TypeError):
                    logger.debug(f"[{account_name}] ⚠️ Invalid amount in transaction: {tx.get('amount')}")
                    stats['errors'] += 1
                    continue
                
                # Get reference (normalized field)
                broker_ref = tx.get("reference") or tx.get("brokerReference") or tx.get("dealReference")
                
                # Get currency (normalized field)
                currency = tx.get("currency")
                
                # Get balance_after (normalized field, may be None)
                balance_after = tx.get("balance_after")
                
                # If cashTransaction exists, prefer its fields (for backward compatibility)
                cash_tx = tx.get("cashTransaction")
                if cash_tx and isinstance(cash_tx, dict):
                    # Override with cashTransaction values if available
                    if cash_tx.get("amount") is not None:
                        try:
                            amount = float(cash_tx.get("amount", 0))
                        except (ValueError, TypeError):
                            pass  # Keep normalized amount
                    if cash_tx.get("reference"):
                        broker_ref = cash_tx.get("reference") or cash_tx.get("brokerReference")
                    if cash_tx.get("currency"):
                        currency = cash_tx.get("currency")
                    if cash_tx.get("balance") is not None:
                        balance_after = cash_tx.get("balance")
                
                # Skip if no broker reference (can't check duplicates)
                if not broker_ref:
                    logger.debug(f"[{account_name}] ⚠️ Skipping transaction without broker_reference")
                    stats['skipped'] += 1
                    continue
                
                # Check if transaction already exists
                if check_transaction_exists(account_id, str(broker_ref)):
                    logger.debug(f"[{account_name}] ⏭️ Transaction already exists: broker_ref={broker_ref}")
                    stats['skipped'] += 1
                    continue
                
                # Insert new transaction
                transaction_id = insert_transaction(
                    account_id=account_id,
                    uni_id=uni_id,
                    transaction_type=tx_type,
                    amount=amount,
                    broker_reference=str(broker_ref),
                    currency=currency,
                    balance_after=balance_after
                )
                
                if transaction_id:
                    stats['inserted'] += 1
                    logger.info(
                        f"[{account_name}] ✅ Inserted transaction: type={tx_type}, "
                        f"amount={amount}, broker_ref={broker_ref}, id={transaction_id}"
                    )
                else:
                    stats['errors'] += 1
                    logger.warning(f"[{account_name}] ⚠️ Failed to insert transaction: type={tx_type}, broker_ref={broker_ref}")
                    
            except Exception as exc:
                stats['errors'] += 1
                logger.error(f"[{account_name}] ❌ Error processing transaction: {exc}", exc_info=True)
                continue
        
        if stats['inserted'] > 0 or stats['total'] > 0:
            logger.info(
                f"[{account_name}] 📊 Processed {stats['total']} transactions: "
                f"{stats['inserted']} inserted, {stats['skipped']} skipped, {stats['errors']} errors"
            )
        
    except Exception as exc:
        logger.error(f"[{account_name}] ❌ Error processing account transactions: {exc}", exc_info=True)
        stats['errors'] += 1
    
    return stats


def main_loop():
    """
    Main loop that runs continuously, fetching transactions for all accounts.
    """
    logger.info("🚀 Starting transaction fetcher (infinite loop, every 5 seconds)")
    logger.info(f"📁 Log file: {LOG_FILE}")
    logger.info(f"🌐 API base URL: {API_BASE_URL}")
    from_date, to_date = get_date_range_yesterday_to_today()
    logger.info(f"⏰ Mode: Date range (yesterday to today) - from {from_date} to {to_date}")
    logger.info(f"🔄 Retry configuration: {MAX_RETRIES} max retries, {RETRY_DELAY}s delay")
    
    iteration = 0
    consecutive_errors = 0
    max_consecutive_errors = 10  # Alert if too many consecutive errors
    
    while True:
        try:
            iteration += 1
            logger.info(f"🔄 Iteration #{iteration} - Fetching transactions for all accounts...")
            
            # Load accounts (refresh on each iteration to get latest broker_accountID)
            accounts = load_accounts_from_api()
            
            if not accounts:
                consecutive_errors += 1
                if consecutive_errors >= max_consecutive_errors:
                    logger.critical(f"⚠️ No accounts found for {consecutive_errors} consecutive iterations - possible API issue!")
                logger.warning("⚠️ No accounts found, backing off %ss before retry...", ACCOUNTS_API_BACKOFF)
                time.sleep(ACCOUNTS_API_BACKOFF)
                continue
            
            # Reset consecutive errors on successful account load
            if consecutive_errors > 0:
                logger.info(f"✅ Recovered: Successfully loaded accounts after {consecutive_errors} failed attempts")
                consecutive_errors = 0
            
            # Statistics tracking
            total_stats = {
                'inserted': 0,
                'skipped': 0,
                'errors': 0,
                'total': 0,
                'accounts_processed': 0,
                'accounts_failed': 0
            }
            
            # Process each account
            for account_name, account_config in accounts.items():
                logger.info(f"[{account_name}] 🔍 Processing account...")
                
                # Only process enabled accounts
                if not account_config.get("enabled", True):
                    logger.info(f"[{account_name}] ⏭️ Account disabled, skipping")
                    continue
                
                # Check if account has broker_accountID (optional - used for matching but not required for fetching)
                broker_accountID = account_config.get("broker_accountID")
                if not broker_accountID:
                    logger.warning(
                        f"[{account_name}] ⚠️ broker_accountID not found in API response. "
                        f"This may mean fetch_accounts.php doesn't return this field. "
                        f"Continuing anyway - broker_accountID is not required for fetching transactions."
                    )
                    # Continue processing - broker_accountID is not strictly required for fetching transactions
                    # It's only used for matching transactions to accounts, which we can do by account_id instead
                
                try:
                    stats = process_account_transactions(account_name, account_config)
                    total_stats['inserted'] += stats['inserted']
                    total_stats['skipped'] += stats['skipped']
                    total_stats['errors'] += stats['errors']
                    total_stats['total'] += stats['total']
                    total_stats['accounts_processed'] += 1
                except Exception as exc:
                    total_stats['accounts_failed'] += 1
                    logger.error(f"[{account_name}] ❌ Fatal error processing account: {exc}", exc_info=True)
                
                # Small delay between accounts to avoid rate limiting
                time.sleep(0.5)
            
            # Log summary
            logger.info(
                f"✅ Iteration #{iteration} complete: "
                f"{total_stats['inserted']} inserted, {total_stats['skipped']} skipped, "
                f"{total_stats['errors']} errors, {total_stats['total']} total transactions, "
                f"{total_stats['accounts_processed']} accounts processed, "
                f"{total_stats['accounts_failed']} accounts failed"
            )
            
        except KeyboardInterrupt:
            logger.info("🛑 Received interrupt signal, shutting down gracefully...")
            break
        except Exception as exc:
            consecutive_errors += 1
            logger.error(f"❌ Error in main loop (consecutive errors: {consecutive_errors}): {exc}", exc_info=True)
            if consecutive_errors >= max_consecutive_errors:
                logger.critical(f"💥 Too many consecutive errors ({consecutive_errors}) - possible system issue!")
        
        # Wait before next iteration
        logger.debug(f"⏳ Waiting {LOOP_INTERVAL} seconds before next iteration...")
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    try:
        main_loop()
    except Exception as exc:
        logger.critical(f"💥 Fatal error: {exc}", exc_info=True)
        raise
