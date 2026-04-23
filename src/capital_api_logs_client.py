"""
Lightweight HTTP client for posting rows to capital_api_logs via flask/log_capital_api_event.php.

Used by background workers (fetch_balances, fetch_active_positions, fetch_transactions,
accounts_listener) so they can record 429 / 401 / 403 events without importing main.py
(which would cause a circular import) and without ever sending admin emails.

Always posts with ``send_email=False``; callers may override to ``True`` only when they
explicitly require email (none of the current background callers should).

Never raises — failures are logged only.
"""

import logging
from typing import Optional

import requests

from .config import API_BASE_URL, CAPITAL_API_LOG_SECRET

logger = logging.getLogger("capital_api_logs_client")


def post_capital_api_log(
    event_type: str,
    *,
    account_id: Optional[int] = None,
    account_name: Optional[str] = None,
    ticker: Optional[str] = None,
    action: Optional[str] = None,
    http_status: Optional[int] = None,
    source: Optional[str] = None,
    message: Optional[str] = None,
    send_email: bool = False,
) -> None:
    """
    POST an append-only row to capital_api_logs and optionally email admins.

    Background fetchers always call this with ``send_email=False``; the PHP endpoint
    also enforces no-email for non-``webhook_queue`` sources on credential event types
    as a second safety gate.

    Args:
        event_type:   e.g. ``'rate_limited'``, ``'invalid_api_key'``, ``'login_failed'``.
        source:       Caller identifier, e.g. ``'fetch_balances'``, ``'fetch_active_positions'``,
                      ``'fetch_transactions'``, ``'accounts_listener_session'``.
        send_email:   Whether to email the 3 configured admin recipients. Default False.
    """
    payload = {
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
        resp = requests.post(url, json=payload, timeout=10)
        if resp.status_code != 200:
            logger.debug(
                "capital_api_logs_client: HTTP %s from log endpoint — %s",
                resp.status_code,
                resp.text[:200],
            )
            return
        result = resp.json()
        if result.get("success"):
            logger.debug(
                "capital_api_logs_client: row id=%s event=%s source=%s",
                result.get("log_id"),
                event_type,
                source,
            )
        else:
            logger.debug(
                "capital_api_logs_client: insert returned success=false: %s",
                result.get("error"),
            )
    except requests.exceptions.RequestException as exc:
        logger.debug("capital_api_logs_client: request failed: %s", exc)
    except Exception as exc:
        logger.debug("capital_api_logs_client: unexpected error: %s", exc)
