#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fetch Active Positions from Capital.com API
Continuously fetches open positions for all accounts and updates the database.
Runs in an infinite loop; interval from config (default 3 minutes).

This script keeps the positions table in sync with Capital.com, so the bot
can start fast and read state from the DB; main.py no longer runs position
sync at startup.
"""

import os
import logging
import time
from typing import Dict, Any

import requests
from .capital_api import CapitalComAPI
from .capital_api_logs_client import post_capital_api_log
from .position_sync import positions_by_asset_to_sync_rows

from .config import API_BASE_URL, POSITIONS_LOOP_INTERVAL, ACCOUNTS_API_BACKOFF, MAIN_APP_URL

BASE_DIR = os.path.expanduser("~/Desktop/SineguAuto")
LOG_FILE = os.path.join(BASE_DIR, "fetch_active_positions.log")
LOOP_INTERVAL = POSITIONS_LOOP_INTERVAL  # seconds

os.makedirs(BASE_DIR, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s - %(levelname)s - [%(name)s] %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
logger = logging.getLogger("fetch_active_positions")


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
        logger.critical(f"Unable to load accounts from API ({url}): {exc}")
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
            "cst": user.get("cst"),
            "x_security_token": user.get("x_security_token"),
            "session_last_used_at": user.get("session_last_used_at"),
        }

    if not accounts:
        logger.warning("No accounts returned by API")
        return {}

    logger.info(f"Loaded {len(accounts)} accounts from API")
    return accounts


def db_update_account_session(account_id, cst: str, x_security_token: str) -> None:
    """Persist session tokens to DB after re-login (for session reuse)."""
    url = f"{API_BASE_URL}/flask/update_account_session.php"
    try:
        resp = requests.post(url, json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token}, timeout=10)
        if resp.ok and resp.json().get("success"):
            logger.debug(f"Session updated for account_id={account_id}")
    except Exception as exc:
        logger.warning(f"Failed to update session for account_id={account_id}: {exc}")


def db_replace_positions(account_name: str, account_id, positions_by_asset: Dict[str, Any]):
    """
    Sync positions for an account via sync_positions.php (upsert by deal_id, reconcile closes).
    positions_by_asset: ticker -> {"count", "prices", "pnls", "deal_ids"} or int (count only).
    """
    rows = positions_by_asset_to_sync_rows(positions_by_asset)
    if not rows:
        logger.debug(f"No position rows to sync for {account_name}")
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
            logger.error(f"sync_positions failed for {account_name}: {result.get('error', 'Unknown error')}")
            return
        logger.info(
            f"Positions synced for {account_name}: upserted={result.get('upserted', len(rows))} "
            f"({len(positions_by_asset)} tickers, {len(rows)} legs)"
        )
    except Exception as exc:
        logger.error(f"Failed syncing positions for {account_name}: {exc}")


def sync_account_positions(account_name: str, account_config: Dict[str, Any]) -> bool:
    """
    Fetch open positions from Capital.com for one account and write to DB.
    Returns True on success, False on failure.
    """
    account_id = account_config.get("id")
    if not account_id:
        logger.warning(f"[{account_name}] Skipping - missing account_id")
        return False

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
        positions = api.get_positions()

        # Check for 429/401/403 before treating empty list as "possible glitch".
        skip = api.should_skip_background_fetch()
        if skip:
            logger.warning(
                "[%s] Skipping positions sync — %s (HTTP %s)",
                account_name,
                skip,
                api._last_login_status_code or api._last_capital_http_status,
            )
            post_capital_api_log(
                skip,
                account_id=account_config.get("id"),
                account_name=account_name,
                http_status=api._last_login_status_code or api._last_capital_http_status,
                source="fetch_active_positions",
                message=f"Positions sync skipped: {skip}",
                send_email=False,
            )
            return False

        if len(positions) == 0:
            logger.warning(
                f"[{account_name}] Capital.com returned 0 positions — skipping DB overwrite "
                f"(possible API glitch); keeping existing DB state"
            )
            return True

        positions_by_asset = {}
        for p in positions:
            epic = p.get("market", {}).get("epic", "UNKNOWN")
            # Normalize epic to ticker: "GBP-JPY" -> "GBPJPY", "TAO-USD" -> "TAOUSD"; no hyphen = use as-is
            ticker = epic.replace("-", "").upper() if "-" in epic else epic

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

            position_pnl = pos_node.get("upl") or 0.0
            if isinstance(position_pnl, (int, float)):
                position_pnl = float(position_pnl)
            else:
                position_pnl = 0.0

            if ticker not in positions_by_asset:
                positions_by_asset[ticker] = {"count": 0, "prices": [], "pnls": [], "deal_ids": []}
            positions_by_asset[ticker]["count"] += 1
            positions_by_asset[ticker]["prices"].append(entry_price)
            positions_by_asset[ticker]["pnls"].append(position_pnl)
            positions_by_asset[ticker]["deal_ids"].append(api.resolve_open_position_deal_id(p))

        db_replace_positions(account_name, account_id, positions_by_asset)
        logger.info(f"[{account_name}] Positions sync complete ({len(positions)} positions)")
        return True
    except Exception as e:
        logger.error(f"[{account_name}] Positions sync error: {e}")
        return False


def main_loop():
    """
    Main loop that runs continuously, syncing positions for all accounts.
    """
    logger.info("Starting positions fetcher (infinite loop)")
    logger.info(f"Log file: {LOG_FILE}")
    logger.info(f"API base URL: {API_BASE_URL}")
    logger.info(f"Refresh interval: {LOOP_INTERVAL} seconds")

    iteration = 0
    while True:
        try:
            iteration += 1
            logger.info(f"Iteration #{iteration} - Syncing positions for all accounts...")

            accounts = load_accounts_from_api()
            if not accounts:
                logger.warning("No accounts found, backing off %ss before retry...", ACCOUNTS_API_BACKOFF)
                time.sleep(ACCOUNTS_API_BACKOFF)
                continue

            successful = 0
            failed = 0
            # Sync master (account_id=1) first — gatekeeper for max increments
            account_items = sorted(
                accounts.items(),
                key=lambda x: (0 if x[1].get("id") == 1 else 1, x[0])
            )
            for account_name, account_config in account_items:
                if not account_config.get("enabled", True):
                    continue
                if sync_account_positions(account_name, account_config):
                    successful += 1
                else:
                    failed += 1
                time.sleep(0.5)

            logger.info(f"Iteration #{iteration} complete: {successful} successful, {failed} failed")

            # Notify main.py to refetch positions from DB so it has the latest (like refresh_bot for positions)
            try:
                r = requests.post(f"{MAIN_APP_URL}/admin/refresh_positions", timeout=5)
                if r.ok and r.json().get("success"):
                    logger.info("Notified main.py to refresh positions from DB")
                else:
                    logger.debug("main.py refresh_positions: %s", r.text if not r.ok else r.json())
            except Exception as exc:
                logger.debug("Could not notify main.py (is it running?): %s", exc)

        except KeyboardInterrupt:
            logger.info("Received interrupt signal, shutting down...")
            break
        except Exception as exc:
            logger.error(f"Error in main loop: {exc}", exc_info=True)

        logger.debug(f"Waiting {LOOP_INTERVAL} seconds before next iteration...")
        time.sleep(LOOP_INTERVAL)


if __name__ == "__main__":
    try:
        main_loop()
    except Exception as exc:
        logger.critical(f"Fatal error: {exc}", exc_info=True)
        raise
