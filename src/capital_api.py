"""
Capital.com API Client
Handles all interactions with the Capital.com trading API.

Session (Create trading session – Capital.com docs):
- POST /api/v1/session with identifier + password; response headers include CST and X-SECURITY-TOKEN.
- Session is active for 10 minutes; after inactivity a new session is required.
- Endpoint limit: 1 request per second.

We use stored tokens from the accounts table (cst, x_security_token, session_last_used_at) for faster
access: when those are present and within the validity window we skip calling the session endpoint.
accounts_listener (or update_account_session.php) writes new tokens to the DB after login so all
scripts can reuse the same session. We treat session as expired 1 min before the 10 min limit.
"""

import json
import logging
import time
from datetime import datetime
from typing import Optional, Dict, Any, Tuple, List, Callable
from urllib.parse import quote

import requests

# Session tokens valid 10 min after last use (Capital.com); we expire 1 min earlier to be safe
SESSION_VALIDITY_SECONDS = 9 * 60  # 9 minutes


def _safe_float(value, default=0.0):
    """
    Safely convert a value to float, handling None, strings, dicts, etc.
    """
    if value is None:
        return float(default)
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        try:
            return float(value)
        except ValueError:
            return float(default)
    if isinstance(value, dict):
        for key in ("balance", "profitLoss"):
            if key in value:
                return _safe_float(value.get(key), default)
        return float(default)
    return float(default)


def deal_id_from_capital_position_row(p: Dict[str, Any]) -> Optional[str]:
    """
    Permanent deal id from a GET /api/v1/positions row (no extra HTTP).

    Capital.com docs: confirmed trades use `dealId`; confirmation payloads may list
    `affectedDeals[].dealId`. We read `position.dealId`, top-level `dealId`, then
    `affectedDeals` on the row or under `position`.
    """
    pos_raw = p.get("position")
    pos_node = pos_raw if isinstance(pos_raw, dict) else {}
    raw = pos_node.get("dealId") or pos_node.get("deal_id") or p.get("dealId") or p.get("deal_id")
    if raw is not None:
        s = str(raw).strip()
        if s:
            return s
    for container in (p, pos_node):
        for key in ("affectedDeals", "affected_deals"):
            arr = container.get(key)
            if not isinstance(arr, list):
                continue
            for ad in arr:
                if not isinstance(ad, dict):
                    continue
                inner = ad.get("dealId") or ad.get("deal_id")
                if inner is not None:
                    s = str(inner).strip()
                    if s:
                        return s
    return None


def deal_reference_from_capital_position_row(p: Dict[str, Any]) -> Optional[str]:
    """Order/confirmation reference (often `o_...`) from a positions row — use confirms API to resolve to dealId."""
    pos_raw = p.get("position")
    pos_node = pos_raw if isinstance(pos_raw, dict) else {}
    raw = (
        pos_node.get("dealReference")
        or pos_node.get("deal_reference")
        or p.get("dealReference")
        or p.get("deal_reference")
    )
    if raw is None:
        return None
    s = str(raw).strip()
    return s or None


def _parse_session_last_used_at(value) -> Optional[datetime]:
    """Parse session_last_used_at from DB (string or datetime) to datetime. Returns None if invalid."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return datetime.strptime(value.strip()[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            try:
                return datetime.fromisoformat(value.replace("Z", "+00:00"))
            except Exception:
                pass
    return None


class CapitalComAPI:
    """
    Capital.com API client for trading operations.
    Optional session reuse: pass cst, security_token, session_last_used_at (and account_id, db_update_session_callback)
    to skip login when tokens are still valid.
    """
    
    def __init__(
        self,
        api_key: str,
        identifier: str,
        password: str,
        demo: bool = False,
        account_name: Optional[str] = None,
        *,
        cst: Optional[str] = None,
        security_token: Optional[str] = None,
        session_last_used_at: Optional[Any] = None,
        account_id: Optional[int] = None,
        db_update_session_callback: Optional[Callable[[int, str, str], None]] = None,
        session_retry_on_429: bool = True,
    ):
        self.api_key = api_key
        self.identifier = identifier
        self.password = password
        self.demo = demo
        self.base_url = "https://demo-api-capital.backend-capital.com" if demo else "https://api-capital.backend-capital.com"
        self.headers = {"X-CAP-API-KEY": api_key, "Content-Type": "application/json"}
        self.account_name = account_name
        self.account_id = account_id
        self.db_update_session_callback = db_update_session_callback
        self._session_last_used_at = _parse_session_last_used_at(session_last_used_at)
        self.cst = cst if cst else None
        self.security_token = security_token if security_token else None
        # When False (background fetchers), login() makes a single attempt on 429 — no retries.
        # When True (trading / webhook path), retries up to 3x with 10s delay as before.
        self.session_retry_on_429: bool = session_retry_on_429
        # HTTP status of the last authenticated Capital.com request (GET/POST/DELETE).
        self._last_capital_http_status: Optional[int] = None

    def _is_session_valid(self) -> bool:
        """True if we have CST and X-SECURITY-TOKEN and they are within validity window (9 min)."""
        if not self.cst or not self.security_token:
            return False
        if self._session_last_used_at is None:
            return False
        elapsed = (datetime.now() - self._session_last_used_at).total_seconds()
        return elapsed < SESSION_VALIDITY_SECONDS

    def _ensure_auth(self) -> bool:
        """Ensure we have valid session tokens. Uses stored tokens if valid, else calls login(). Returns True if ready."""
        if self._is_session_valid():
            return True
        return self.login()

    def _handle_401(self) -> bool:
        """Clear session, re-login, and optionally persist new tokens. Returns True if login succeeded."""
        self.cst = None
        self.security_token = None
        if not self.login():
            return False
        if self.account_id and self.db_update_session_callback and self.cst and self.security_token:
            try:
                self.db_update_session_callback(self.account_id, self.cst, self.security_token)
            except Exception as e:
                logging.warning(f"[Capital.com] Failed to persist session after re-login: {e}")
        return True

    def login(self) -> bool:
        """
        Authenticate with Capital.com API and retrieve session tokens.

        When ``session_retry_on_429=True`` (default / trading path): retries up to 2 times with
        a 10s delay on 429 so transient rate limits recover automatically.

        When ``session_retry_on_429=False`` (background fetchers / accounts_listener session
        loop): single attempt only — on 429 log once, set ``_last_login_status_code = 429``,
        return False immediately so the caller can skip the account without a 30s stall.

        Sets ``_last_login_status_code`` on any failure so callers can distinguish 429 from
        invalid credentials (401 / 403 / other).
        Returns True on success, False on failure.
        """
        self._last_login_status_code = None
        max_retries = 2 if self.session_retry_on_429 else 0
        retry_delay = 10  # seconds — only used when session_retry_on_429 is True

        for attempt in range(max_retries + 1):
            logging.info(
                f"[Capital.com] Attempting login for {self.identifier} (demo={self.demo})"
                + (f" (retry {attempt}/{max_retries})" if attempt > 0 else "")
            )
            try:
                url = f"{self.base_url}/api/v1/session"
                payload = {"identifier": self.identifier, "password": self.password}
                resp = requests.post(url, json=payload, headers=self.headers, timeout=15)

                if resp.status_code == 429:
                    self._last_login_status_code = 429
                    if self.session_retry_on_429 and attempt < max_retries:
                        logging.warning(
                            f"[Capital.com] Rate limited (429) for {self.identifier}. "
                            f"Retrying in {retry_delay}s... (attempt {attempt + 1}/{max_retries + 1})"
                        )
                        time.sleep(retry_delay)
                        continue
                    logging.warning(
                        f"[Capital.com] Login skipped — rate limited (429) for {self.identifier}"
                        + (" (background fetch, no retry)" if not self.session_retry_on_429 else " (max retries reached)")
                    )
                    return False

                if resp.status_code in (200, 201):
                    self.cst = resp.headers.get("CST")
                    self.security_token = resp.headers.get("X-SECURITY-TOKEN")
                    logging.info(
                        f"[Capital.com] Login successful for {self.identifier}"
                        + (f" (after {attempt} retries)" if attempt > 0 else "")
                    )
                    return True

                self._last_login_status_code = resp.status_code
                logging.error(
                    f"[Capital.com] Login failed for {self.identifier} → {resp.status_code} {resp.text}"
                )
                return False
            except Exception as e:
                self._last_login_status_code = None
                logging.error(f"❌ login: {e}")
                if self.session_retry_on_429 and attempt < max_retries:
                    logging.warning(
                        f"[Capital.com] Exception during login for {self.identifier}. "
                        f"Retrying in {retry_delay}s... (attempt {attempt + 1}/{max_retries + 1})"
                    )
                    time.sleep(retry_delay)
                    continue
                return False

        return False

    def _auth_headers(self) -> Dict[str, str]:
        """
        Build authenticated headers with session tokens.
        """
        h = self.headers.copy()
        if self.cst:
            h["CST"] = self.cst
        if self.security_token:
            h["X-SECURITY-TOKEN"] = self.security_token
        return h

    def should_skip_background_fetch(self) -> Optional[str]:
        """
        Return a skip reason string when the last Capital.com interaction produced an error that
        background fetchers should treat as "skip this account, log a row, move on".

        Returns one of: ``'rate_limited'``, ``'invalid_api_key'``, ``'login_failed'``, or ``None``
        (no skip — everything is fine or the error is unrelated).

        Intended only for background fetchers (``session_retry_on_429=False``); trading path does
        its own structured result via ``_capital_session_error_result``.
        """
        login_code = getattr(self, "_last_login_status_code", None)
        last_http  = getattr(self, "_last_capital_http_status", None)
        if login_code == 429 or last_http == 429:
            return "rate_limited"
        if login_code == 401 or last_http == 401:
            return "invalid_api_key"
        if login_code in (403,) or last_http in (403,):
            return "login_failed"
        return None

    def _request_get(self, url: str, params: Optional[Dict] = None, timeout: int = 15):
        """GET with auth; on 401 re-login and retry once. Returns response or None."""
        if not self._ensure_auth():
            return None
        resp = requests.get(url, headers=self._auth_headers(), params=params, timeout=timeout)
        self._last_capital_http_status = resp.status_code
        if resp.status_code == 401:
            if self._handle_401():
                resp = requests.get(url, headers=self._auth_headers(), params=params, timeout=timeout)
                self._last_capital_http_status = resp.status_code
        return resp

    def _request_post(self, url: str, json_payload: Optional[Dict] = None, timeout: int = 20):
        """POST with auth; on 401 re-login and retry once. Returns response."""
        if not self._ensure_auth():
            return None
        resp = requests.post(url, json=json_payload, headers=self._auth_headers(), timeout=timeout)
        self._last_capital_http_status = resp.status_code
        if resp.status_code == 401:
            if self._handle_401():
                resp = requests.post(url, json=json_payload, headers=self._auth_headers(), timeout=timeout)
                self._last_capital_http_status = resp.status_code
        return resp

    def _request_delete(self, url: str, timeout: int = 15):
        """DELETE with auth; on 401 re-login and retry once. Returns response."""
        if not self._ensure_auth():
            return None
        resp = requests.delete(url, headers=self._auth_headers(), timeout=timeout)
        self._last_capital_http_status = resp.status_code
        if resp.status_code == 401:
            if self._handle_401():
                resp = requests.delete(url, headers=self._auth_headers(), timeout=timeout)
                self._last_capital_http_status = resp.status_code
        return resp

    def get_account_info(
        self,
        db_update_account_balance: Optional[callable] = None,
        db_get_account_deposit_amount: Optional[callable] = None,
    ) -> Optional[Dict[str, Any]]:
        """
        Fetch balance, available capital, deposit (margin used), unrealized P&L and (optionally) realized P&L.
        
        Args:
            db_update_account_balance: Optional callback to update database with account info.
            db_get_account_deposit_amount: Optional callback that returns the initial deposit
                for this account (used to compute realized PnL).
        
        Returns:
            Dictionary with account information including balance, available, deposit,
            unrealized_pnl, equity, and optionally realized_pnl.
        """
        try:
            url = f"{self.base_url}/api/v1/accounts"
            resp = self._request_get(url, timeout=15)
            if resp is None:
                return None
            if resp.status_code == 200:
                data = resp.json()
                logging.info(f"Account response: {json.dumps(data, indent=2)}")
                
                accounts = data.get("accounts", [])
                # Some responses use a single account object or top-level balance; normalize to list
                if not accounts and isinstance(data, dict):
                    if "balance" in data or "equity" in data or "deposit" in data:
                        accounts = [data]
                if accounts:
                    total_balance = 0.0
                    total_available = 0.0
                    total_deposit = 0.0
                    total_pnl = 0.0
                    primary_account = None
                    primary_balance = float("-inf")
                    account_details = []

                    for acct in accounts:
                        balance_node = acct.get("balance", {}) or {}
                        bal = _safe_float(balance_node.get("balance", acct.get("balance")))
                        avail = _safe_float(balance_node.get("available", acct.get("available")))
                        dep = _safe_float(balance_node.get("deposit", acct.get("deposit")))
                        pnl = _safe_float(balance_node.get("profitLoss", acct.get("profitLoss")))

                        total_balance += bal
                        total_available += avail
                        total_deposit += dep
                        total_pnl += pnl

                        if acct.get("preferred") and primary_account is None:
                            primary_account = acct
                            primary_balance = bal
                        elif primary_account is None or bal > primary_balance:
                            primary_account = acct
                            primary_balance = bal

                        account_details.append({
                            "accountId": acct.get("accountId"),
                            "accountName": acct.get("accountName"),
                            "currency": acct.get("currency"),
                            "balance": bal,
                            "available": avail,
                            "deposit": dep,
                            "profitLoss": pnl,
                        })

                    margin_used = max(0.0, total_deposit - total_available)
                    # Calculate equity: deposit_amount (which includes realized P&L) + unrealized P&L
                    total_equity = total_deposit + total_pnl

                    # NOTE: realized_pnl is NOT calculated here - it's always computed from trades table (SUM of pnl)
                    # Never use realized_pnl as fallback - always calculate from trades table

                    # Update database if callback provided
                    if self.account_name and db_update_account_balance:
                        primary_account_id = primary_account.get("accountId") if primary_account else None
                        primary_currency = primary_account.get("currency") if primary_account else None
                        db_update_account_balance(
                            self.account_name,
                            balance=total_balance,
                            # realized_pnl is NOT passed - always calculated from trades table
                            unrealized_pnl=total_pnl,
                            equity=total_equity,
                            deposit_amount=total_deposit,  # Update deposit_amount column with deposit from API
                            broker_accountID=primary_account_id,
                            currency_type=primary_currency,  # Update currency_type from Capital.com API
                        )

                    result: Dict[str, Any] = {
                        "balance": total_balance,
                        "available": total_available,
                        "deposit": total_deposit,
                        "profitLoss": total_pnl,  # Keep for backward compatibility, but this is unrealized_pnl
                        "unrealized_pnl": total_pnl,
                        "equity": total_equity,
                        "marginUsed": margin_used,
                        "accounts": account_details,
                        "primaryAccount": {
                            "accountId": primary_account.get("accountId") if primary_account else None,
                            "accountName": primary_account.get("accountName") if primary_account else None,
                            "currency": primary_account.get("currency") if primary_account else None,
                            "balance": primary_balance if primary_account else None,
                        },
                    }
                    
                    # NOTE: realized_pnl is NOT included in result - always calculated from trades table
                    return result
            else:
                logging.error(f"Account info error: {resp.status_code} - {resp.text}")
        except Exception as e:
            logging.error(f"get_account_info error: {e}")
        
        return None

    def get_positions(self) -> list:
        """
        Fetch all open positions from Capital.com.
        
        Returns:
            List of position objects.
        """
        try:
            url = f"{self.base_url}/api/v1/positions"
            resp = self._request_get(url, timeout=15)
            if resp is not None and resp.status_code == 200:
                return resp.json().get("positions", [])
        except Exception as e:
            logging.error(f"❌ get_positions: {e}")
        return []

    def confirm_deal_reference(self, deal_reference: str) -> Optional[str]:
        """
        GET /api/v1/confirms/{dealReference} — resolves an order reference (e.g. `o_...`)
        to the permanent `dealId` shown in the confirmation payload / affectedDeals.
        """
        ref = str(deal_reference).strip()
        if not ref:
            return None
        try:
            path_seg = quote(ref, safe="-_.")
            url = f"{self.base_url}/api/v1/confirms/{path_seg}"
            resp = self._request_get(url, timeout=15)
            if resp is None or resp.status_code != 200:
                if resp is not None and resp.status_code != 404:
                    logging.debug(
                        "[Capital.com] confirms/%s → HTTP %s", ref[:32], resp.status_code
                    )
                return None
            body = resp.json()
            if not isinstance(body, dict):
                return None
            did = body.get("dealId") or body.get("deal_id")
            if did is not None:
                s = str(did).strip()
                if s:
                    return s
            for ad in body.get("affectedDeals") or body.get("affected_deals") or []:
                if isinstance(ad, dict):
                    inner = ad.get("dealId") or ad.get("deal_id")
                    if inner is not None:
                        s = str(inner).strip()
                        if s:
                            return s
        except Exception as e:
            logging.debug("[Capital.com] confirm_deal_reference(%s): %s", ref[:32], e)
        return None

    def resolve_open_position_deal_id(self, p: Dict[str, Any]) -> Optional[str]:
        """
        Best-effort permanent deal id for DB / close_position: parse the positions row first,
        then Capital.com confirms endpoint if only dealReference (e.g. after create) is present.
        """
        did = deal_id_from_capital_position_row(p)
        if did:
            return did
        ref = deal_reference_from_capital_position_row(p)
        if not ref:
            return None
        return self.confirm_deal_reference(ref)

    def get_position_by_deal_id(self, deal_id: str) -> Optional[Dict[str, Any]]:
        """GET /api/v1/positions/{dealId} — single open position (same shape as list rows when present)."""
        did = str(deal_id).strip()
        if not did:
            return None
        try:
            path_seg = quote(did, safe="-_.")
            url = f"{self.base_url}/api/v1/positions/{path_seg}"
            resp = self._request_get(url, timeout=10)
            if resp is not None and resp.status_code == 200:
                body = resp.json()
                return body if isinstance(body, dict) else None
        except Exception as e:
            logging.debug("[Capital.com] get_position_by_deal_id: %s", e)
        return None

    def _level_and_upl_from_position_payload(self, row: Dict[str, Any]) -> Tuple[float, float]:
        """Extract open level and unrealized PnL from a positions API row or single-position body."""
        pos_node = row.get("position") if isinstance(row.get("position"), dict) else row
        if not isinstance(pos_node, dict):
            pos_node = {}
        entry = (
            pos_node.get("openLevel")
            or pos_node.get("level")
            or pos_node.get("entryLevel")
            or row.get("openLevel")
            or row.get("level")
            or row.get("entryLevel")
            or 0.0
        )
        try:
            entry_f = float(entry)
        except (TypeError, ValueError):
            entry_f = 0.0
        raw_upl = pos_node.get("upl") if pos_node else row.get("upl")
        try:
            upl_f = float(raw_upl) if raw_upl is not None else 0.0
        except (TypeError, ValueError):
            upl_f = 0.0
        return entry_f, upl_f

    def resolve_market_order_fill(
        self,
        place_order_result: Dict[str, Any],
        epic_hint: str,
        *,
        max_attempts: int = 8,
        delay_sec: float = 0.35,
    ) -> Tuple[Optional[str], float, float]:
        """
        After POST /api/v1/positions (market), resolve permanent dealId and read level + upl.

        Returns:
            (deal_id or None, open_level, unrealized_upl)
        """
        ref = (place_order_result or {}).get("dealReference")
        if not ref:
            return None, 0.0, 0.0
        ref_s = str(ref).strip()
        epic_norm = (epic_hint or "").replace("-", "").upper()
        for _ in range(max_attempts):
            deal_id = self.confirm_deal_reference(ref_s)
            if deal_id:
                row = self.get_position_by_deal_id(deal_id)
                if row:
                    entry_f, upl_f = self._level_and_upl_from_position_payload(row)
                    return deal_id, entry_f, upl_f
                for p in self.get_positions():
                    if self.resolve_open_position_deal_id(p) != deal_id:
                        continue
                    p_epic = (p.get("market", {}) or {}).get("epic", "") or ""
                    p_norm = p_epic.replace("-", "").upper()
                    if epic_norm and p_norm and epic_norm not in p_norm and p_norm not in epic_norm:
                        continue
                    entry_f, upl_f = self._level_and_upl_from_position_payload(p)
                    return deal_id, entry_f, upl_f
                return deal_id, 0.0, 0.0
            time.sleep(delay_sec)
        return None, 0.0, 0.0

    def place_order(self, epic: str, direction: str, size: float) -> Tuple[int, Dict]:
        """
        Place a new order (BUY/SELL) as market order.
        
        Args:
            epic: Market epic identifier
            direction: "BUY" or "SELL"
            size: Order size
        
        Returns:
            Tuple of (status_code, response_dict)
        """
        try:
            url = f"{self.base_url}/api/v1/positions"
            payload = {
                "epic": epic,
                "direction": direction,
                "size": size,
                "orderType": "MARKET",
            }
            resp = self._request_post(url, json_payload=payload, timeout=20)
            if resp is None:
                return 500, {}
            if resp.status_code in (200, 201):
                return resp.status_code, resp.json()
            # Capture actual error body from Capital.com (4xx/5xx)
            try:
                err_body = resp.json()
            except Exception:
                err_body = {"error": resp.text or f"HTTP {resp.status_code}"}
            logging.error(f"[Capital.com] place_order {resp.status_code} response: {err_body}")
            return resp.status_code, err_body
        except Exception as e:
            logging.error(f"❌ place_order: {e}")
            return 500, {}

    def get_market_info(self, epic: str) -> Optional[Dict]:
        """
        Fetch market information for a given epic.
        
        Args:
            epic: Market epic identifier
        
        Returns:
            Market information dictionary or None on error
        """
        try:
            url = f"{self.base_url}/api/v1/markets/{epic}"
            resp = self._request_get(url, timeout=10)
            if resp is not None and resp.status_code == 200:
                return resp.json()
        except Exception as e:
            logging.warning(f"Could not get market info for {epic}: {e}")
        return None

    def close_position(self, deal_id: str) -> Tuple[int, Dict]:
        """
        Close a position by deal ID.
        
        Args:
            deal_id: Position deal ID to close
        
        Returns:
            Tuple of (status_code, response_dict)
        """
        try:
            url = f"{self.base_url}/api/v1/positions/{deal_id}"
            resp = self._request_delete(url, timeout=15)
            if resp is None:
                return 500, {}
            return resp.status_code, (resp.json() if resp.status_code in (200, 201) else {})
        except Exception as e:
            logging.error(f"❌ close_position: {e}")
            return 500, {}

    def get_transaction_history(
        self,
        from_date: Optional[str] = None,
        to_date: Optional[str] = None,
        last_period: Optional[int] = None,
        transaction_type: Optional[str] = None
    ) -> Optional[List[Dict[str, Any]]]:
        """
        Fetch transaction history from Capital.com API.
        
        Args:
            from_date: Start date in format YYYY-MM-DDTHH:MM:SS (e.g., 2022-04-01T01:01:00)
            to_date: End date in format YYYY-MM-DDTHH:MM:SS (e.g., 2022-04-01T01:01:00)
            last_period: Limits the timespan in seconds through to current time (default: 600 = 10 minutes)
            transaction_type: Filter by specific transaction type (e.g., 'DEPOSIT', 'WITHDRAWAL')
        
        Returns:
            List of normalized transaction dictionaries or None on error
        """
        try:
            url = f"{self.base_url}/api/v1/history/transactions"
            params = {}
            
            # Use date range if provided (takes precedence over lastPeriod per API docs)
            if from_date and to_date:
                params["from"] = from_date
                params["to"] = to_date
                logging.info(f"[Capital.com] Using date range: from={from_date}, to={to_date}")
            elif last_period is not None:
                logging.info(f"[Capital.com] Using lastPeriod={last_period}")
                params["lastPeriod"] = last_period
            else:
                # Default to 10 minutes if nothing specified
                logging.warning(f"[Capital.com] No date range or lastPeriod specified, using default lastPeriod=600")
                params["lastPeriod"] = 600
            
            # Add type filter if specified
            if transaction_type:
                params["type"] = transaction_type
                logging.debug(f"[Capital.com] Filtering by transaction type: {transaction_type}")
            
            resp = self._request_get(url, params=params, timeout=30)
            if resp is None:
                return None
            if resp.status_code == 200:
                data = resp.json()
                all_transactions = data.get("transactions", [])
                
                if not isinstance(all_transactions, list):
                    logging.error(f"[Capital.com] Invalid transactions format: expected list, got {type(all_transactions)}")
                    return None
                
                logging.info(f"[Capital.com] Fetched {len(all_transactions)} transactions from API")
                
                # Normalize transaction data: Capital.com API uses different field names
                # API returns: transactionType, size, date, dateUtc, reference
                # We normalize to: type, amount, date, reference, balance_after (if available)
                normalized_transactions = []
                for tx in all_transactions:
                    if not isinstance(tx, dict):
                        continue
                    
                    # Extract balance_after if available (check multiple possible field names)
                    balance_after = (
                        tx.get("balanceAfter") or 
                        tx.get("balance_after") or 
                        tx.get("balanceAfterTransaction") or
                        tx.get("balance") or
                        None
                    )
                    
                    normalized = {
                        "type": tx.get("transactionType", tx.get("type", "UNKNOWN")),
                        "amount": tx.get("size", tx.get("amount", 0)),
                        "date": tx.get("dateUtc", tx.get("date", "")),
                        "reference": tx.get("reference", tx.get("referenceId", "")),
                        "currency": tx.get("currency", ""),
                        "status": tx.get("status", ""),
                        "instrumentName": tx.get("instrumentName", ""),
                        "note": tx.get("note", ""),
                        "balance_after": balance_after,
                        # Keep original cashTransaction if present
                        "cashTransaction": tx.get("cashTransaction"),
                    }
                    normalized_transactions.append(normalized)
                
                return normalized_transactions
            elif resp.status_code == 429:
                logging.warning(f"[Capital.com] Transaction history rate limited (HTTP 429) — skip fetch")
                return None
            elif resp.status_code == 401:
                logging.error(f"[Capital.com] Authentication failed (HTTP 401) - login may have expired")
                return None
            elif resp.status_code == 403:
                logging.error(f"[Capital.com] Forbidden (HTTP 403) - insufficient permissions")
                return None
            elif resp.status_code == 400:
                # 400 Bad Request - often means invalid date range
                error_text = resp.text[:500] if resp.text else "No error message"
                try:
                    error_json = resp.json()
                    error_code = error_json.get("errorCode", "unknown")
                    logging.error(
                        f"[Capital.com] Bad Request (HTTP 400): {error_code} - {error_text}\n"
                        f"  Date range used: from={from_date}, to={to_date}"
                    )
                except:
                    logging.error(f"[Capital.com] Bad Request (HTTP 400): {error_text}\n  Date range used: from={from_date}, to={to_date}")
                return None
            else:
                error_text = resp.text[:200] if resp.text else "No error message"
                logging.error(f"[Capital.com] Transaction history error: HTTP {resp.status_code} - {error_text}")
                return None
                
        except Exception as e:
            logging.error(f"❌ get_transaction_history: {e}", exc_info=True)
            return None

