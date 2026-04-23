#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Accounts listener: one Flask app that
- Receives webhook from PHP (connect_broker / update_broker), forwards to main.py refresh.
- Runs a background session-refresh loop: refreshes Capital.com sessions and writes CST + x_security_token
  into the accounts table (via update_account_session.php) so fetch_balances, fetch_transactions, etc. can reuse
  the session and avoid relogin. This replaces any standalone login-loop script.
- On invalid credentials (401/403), logs only — never deletes accounts from the DB.
- Exposes POST /validate_broker to validate credentials before connect/update.
Runs on port 5001 so main.py stays purely for trade insertion.
"""

import logging
import threading
import time
from typing import Dict, Any

import requests
from flask import Flask, request, jsonify
from .capital_api import CapitalComAPI
from .capital_api_logs_client import post_capital_api_log

from .config import (
    API_BASE_URL,
    ACCOUNTS_LISTENER_PORT,
    ACCOUNTS_LISTENER_SECRET,
    MAIN_APP_URL,
    LOGIN_LOOP_INTERVAL,
    ACCOUNTS_API_BACKOFF,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - [%(name)s] %(message)s",
)
logger = logging.getLogger("accounts_listener")

app = Flask(__name__)


# ---------- Session refresh helpers (background thread) ----------
def load_accounts_from_api() -> Dict[str, Dict[str, Any]]:
    """Load all accounts from the database via PHP API. Uses shared session to avoid socket exhaustion."""
    url = f"{API_BASE_URL}/flask/fetch_accounts.php"
    try:
        resp = requests.get(url, timeout=10)
        resp.raise_for_status()
        payload = resp.json()
    except Exception as exc:
        logger.warning("Unable to load accounts from API (%s): %s", url, exc)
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
            "has_overdue_billing": bool(user.get("has_overdue_billing", 0)),
        }
    return accounts


def db_update_account_session(account_id, cst: str, x_security_token: str) -> bool:
    """Store session tokens in DB so fetch_balances, fetch_transactions, etc. can reuse session (no relogin).
    PHP must UPDATE accounts SET cst=?, x_security_token=?, session_last_used_at=NOW() WHERE id=?.
    """
    url = f"{API_BASE_URL}/flask/update_account_session.php"
    try:
        resp = requests.post(
            url,
            json={"account_id": account_id, "cst": cst, "x_security_token": x_security_token},
            timeout=10,
        )
        resp.raise_for_status()
        ok = (resp.json() or {}).get("success", False)
        if not ok:
            logger.warning("update_account_session returned success=false for account_id=%s", account_id)
        return ok
    except Exception as exc:
        # Don't fail the login loop (no endless retry), but do log so you can fix the PHP.
        logger.warning("update_account_session failed for account_id=%s (tokens not saved): %s", account_id, exc)
        return False


def refresh_account_session(account_name: str, account_config: Dict[str, Any]) -> bool:
    """Log in to Capital.com for one account and store session in DB. Never deletes accounts.

    Uses ``session_retry_on_429=False`` so a rate-limited account is skipped immediately
    (single attempt) rather than blocking the loop for 20–30 seconds.  The failure is
    recorded in ``capital_api_logs`` without an admin email.
    """
    account_id = account_config.get("id")
    if not account_id:
        return False
    try:
        api = CapitalComAPI(
            account_config["api_key"],
            account_config["identifier"],
            account_config["password"],
            account_config.get("demo", False),
            account_name=account_name,
            session_retry_on_429=False,
        )
        if not api.login():
            status = getattr(api, "_last_login_status_code", None)
            if status == 429:
                logger.warning("[%s] Session refresh skipped — rate limited (429).", account_name)
                post_capital_api_log(
                    "rate_limited",
                    account_id=account_id,
                    account_name=account_name,
                    http_status=429,
                    source="accounts_listener_session",
                    message="Session refresh skipped: rate limited (429)",
                    send_email=False,
                )
                return False
            if status in (401, 403):
                event_type = "invalid_api_key" if status == 401 else "login_failed"
                logger.warning(
                    "[%s] Session refresh failed — invalid credentials (HTTP %s); fix in DB — account not deleted.",
                    account_name,
                    status,
                )
                post_capital_api_log(
                    event_type,
                    account_id=account_id,
                    account_name=account_name,
                    http_status=status,
                    source="accounts_listener_session",
                    message=f"Session refresh failed: HTTP {status}",
                    send_email=False,
                )
            else:
                logger.warning("[%s] Session refresh failed (status=%s); transient/unknown.", account_name, status)
            return False
        cst = api.cst
        security_token = api.security_token
        if not cst or not security_token:
            return False
        return db_update_account_session(account_id, cst, security_token)
    except Exception as e:
        logger.warning("[%s] Error refreshing session: %s", account_name, e)
        return False


def _login_loop_thread() -> None:
    """Background thread: refresh sessions for all accounts."""
    logger.info("Login loop thread started (interval=%ss)", LOGIN_LOOP_INTERVAL)
    iteration = 0
    while True:
        try:
            iteration += 1
            accounts = load_accounts_from_api()
            if not accounts:
                logger.debug("No accounts from API, backing off %ss", ACCOUNTS_API_BACKOFF)
                time.sleep(ACCOUNTS_API_BACKOFF)
                continue
            successful = 0
            failed = 0
            for account_name, account_config in accounts.items():
                if not account_config.get("enabled", True):
                    continue
                if account_config.get("has_overdue_billing"):
                    continue
                if refresh_account_session(account_name, account_config):
                    successful += 1
                else:
                    failed += 1
                time.sleep(2)  # delay between accounts to reduce rate limiting
            logger.info("Login loop iteration #%s: %s ok, %s failed", iteration, successful, failed)
        except Exception as exc:
            logger.error("Login loop error: %s", exc, exc_info=True)
        time.sleep(LOGIN_LOOP_INTERVAL)


# ---------- Routes ----------
@app.route("/accounts_updated", methods=["POST"])
def accounts_updated():
    """Receive webhook from PHP; validate secret and forward to main.py /admin/refresh_bot."""
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    secret = data.get("secret") or data.get("webhook_secret")
    if secret != ACCOUNTS_LISTENER_SECRET:
        logger.warning("Rejected /accounts_updated: invalid or missing secret")
        return jsonify({"success": False, "error": "Unauthorized"}), 403

    refresh_url = f"{MAIN_APP_URL.rstrip('/')}/admin/refresh_bot"
    try:
        resp = requests.post(refresh_url, json={}, timeout=15)
        if resp.status_code == 200:
            logger.info("Forwarded to main.py /admin/refresh_bot: success")
            return jsonify({"success": True, "forwarded": True}), 200
        return jsonify({"success": True, "forwarded": False, "main_status": resp.status_code}), 200
    except requests.exceptions.RequestException as e:
        logger.error("Failed to forward to main.py: %s", e)
        return jsonify({"success": True, "forwarded": False, "error": str(e)}), 200


@app.route("/validate_broker", methods=["POST"])
def validate_broker():
    """
    Validate Capital.com credentials (try login). Call before connect/update broker for immediate feedback.
    POST JSON: { "secret": "...", "api_key": "...", "identifier": "email@...", "password": "...", "demo": false }
    Returns: { "valid": true } or { "valid": false, "error": "Invalid API or password" }
    """
    try:
        data = request.get_json(silent=True) or {}
    except Exception:
        data = {}
    secret = data.get("secret") or data.get("webhook_secret")
    if secret != ACCOUNTS_LISTENER_SECRET:
        return jsonify({"valid": False, "error": "Unauthorized"}), 403

    api_key = (data.get("api_key") or "").strip()
    identifier = (data.get("identifier") or data.get("email") or "").strip()
    password = (data.get("password") or "").strip()
    demo = bool(data.get("demo", False))

    if not api_key or not identifier or not password:
        return jsonify({"valid": False, "error": "Missing api_key, identifier, or password"}), 400

    try:
        api = CapitalComAPI(api_key, identifier, password, demo, account_name="validate")
        if api.login():
            return jsonify({"valid": True}), 200
        return jsonify({"valid": False, "error": "Invalid API or password"}), 200
    except Exception as e:
        logger.warning("validate_broker login error: %s", e)
        return jsonify({"valid": False, "error": "Invalid API or password"}), 200


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok", "service": "accounts_listener"}), 200


if __name__ == "__main__":
    logger.info("Starting accounts listener on port %s (forwarding to %s)", ACCOUNTS_LISTENER_PORT, MAIN_APP_URL)
    threading.Thread(target=_login_loop_thread, daemon=True).start()
    app.run(host="0.0.0.0", port=ACCOUNTS_LISTENER_PORT, debug=False)
