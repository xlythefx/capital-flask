#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
List Active Positions with Epic Names from Capital.com API

Runs every 10 seconds: fetches open positions for all accounts and prints
the raw epic name (and direction, dealId, size, etc.). Does not write to
the database. Use this to see exactly what Capital.com returns for
matching in EXIT_LONG / EXIT_SHORT. Ctrl+C to stop.
"""

import sys
import time
from pathlib import Path
from typing import Dict, Any

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import requests
from src.capital_api import CapitalComAPI

try:
    from src.config import API_BASE_URL
except ImportError:
    API_BASE_URL = "http://localhost/sinegu-api"


def load_accounts_from_api() -> Dict[str, Dict[str, Any]]:
    """Load all accounts from the database via PHP API."""
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        print(f"ERROR: Unable to load accounts from API ({url}): {exc}", file=sys.stderr)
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
        print("No accounts returned by API", file=sys.stderr)
        return {}
    return accounts


def db_update_account_session(account_id, cst: str, x_security_token: str) -> None:
    """Persist session tokens to DB after re-login (optional, for reuse)."""
    url = f"{API_BASE_URL}/flask/update_account_session.php"
    try:
        requests.post(
            url,
            json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token},
            timeout=10,
        )
    except Exception:
        pass


def fetch_and_print_epics(account_name: str, account_config: Dict[str, Any]) -> None:
    """Fetch positions from Capital.com and print epic (and key fields) for each."""
    account_id = account_config.get("id")
    if not account_id:
        print(f"  [{account_name}] Skipping - missing account_id")
        return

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
        positions = api.get_positions()
    except Exception as e:
        print(f"  [{account_name}] ERROR: {e}")
        return

    if not positions:
        print(f"  [{account_name}] No open positions")
        return

    print(f"  [{account_name}] {len(positions)} position(s):")
    for i, p in enumerate(positions):
        market = p.get("market", {}) or {}
        epic = market.get("epic", "")
        instrument_name = market.get("instrumentName") or market.get("name") or ""
        pos_node = p.get("position", {}) or {}
        direction = pos_node.get("direction") or p.get("direction") or ""
        deal_id = pos_node.get("dealId") or ""
        size = pos_node.get("size") or p.get("size") or ""
        upl = pos_node.get("upl") or ""
        open_level = pos_node.get("openLevel") or pos_node.get("level") or ""

        print(f"    #{i+1}  epic={epic!r}  direction={direction!r}  dealId={deal_id}  size={size}  upl={upl}  openLevel={open_level}")
        if instrument_name:
            print(f"         instrumentName={instrument_name!r}")
    print()


INTERVAL_SECONDS = 10


def main():
    print("=" * 60)
    print("Active positions – epic names from Capital.com (every 10s)")
    print("=" * 60)
    print(f"API base: {API_BASE_URL}")
    print("Ctrl+C to stop.\n")

    iteration = 0
    while True:
        try:
            iteration += 1
            print(f"--- Iteration #{iteration} @ {time.strftime('%Y-%m-%d %H:%M:%S')} ---")

            accounts = load_accounts_from_api()
            if not accounts:
                print("No accounts returned by API\n")
                time.sleep(INTERVAL_SECONDS)
                continue

            account_items = sorted(
                accounts.items(),
                key=lambda x: (0 if x[1].get("id") == 1 else 1, x[0]),
            )
            for account_name, account_config in account_items:
                if not account_config.get("enabled", True):
                    print(f"  [{account_name}] Skipping (disabled)")
                    continue
                fetch_and_print_epics(account_name, account_config)

            time.sleep(INTERVAL_SECONDS)
        except KeyboardInterrupt:
            print("\nStopped.")
            break
        except Exception as exc:
            print(f"Error: {exc}", file=sys.stderr)
            time.sleep(INTERVAL_SECONDS)


if __name__ == "__main__":
    main()
