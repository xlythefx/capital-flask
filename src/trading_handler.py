"""
Trading handlers for ADD and EXIT operations.
"""

import logging
from datetime import datetime
from typing import Any, Dict, Optional, Tuple

from .telegram_utils import tg_send


def is_master_at_max_increments(
    ticker: str,
    api_base_url: str,
    max_increments: Dict[str, int],
    max_increments_default: int,
    positions_state: Dict[str, Dict[str, int]]
) -> Tuple[bool, int, int]:
    """
    Check if account_id = 1 (master account) has reached max increments for a ticker via PHP API.
    If master is at max, all other accounts should be blocked from placing orders.
    
    Returns:
        tuple: (is_blocked: bool, master_count: int, max_inc: int)
    """
    import requests
    
    try:
        url = f"{api_base_url}/flask/check_master_max.php"
        params = {"ticker": ticker}
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        
        if not result.get("success"):
            error_msg = result.get("error", "Unknown error")
            logging.error(f"[API] ❌ Failed checking master max increments for {ticker}: {error_msg}")
            # Fallback to in-memory state
            master_state = positions_state.get("master", {})
            master_count = master_state.get(ticker, 0)
            max_inc = max_increments.get(ticker, max_increments_default)
            is_blocked = master_count >= max_inc
            return is_blocked, master_count, max_inc
        
        db_master_count = int(result.get("master_count", 0))
        in_memory_count = positions_state.get("master", {}).get(ticker, 0)
        master_count = max(db_master_count, in_memory_count)
        max_inc = int(result.get("max_increments", max_increments_default))
        is_blocked = master_count >= max_inc

        if is_blocked:
            logging.warning(
                f"🚫 MAX INCREMENTS REACHED: Master account (account_id=1) has {master_count}/{max_inc} increments for {ticker}. "
                f"Blocking all orders for this ticker across all accounts."
            )
        
        return is_blocked, master_count, max_inc
    except Exception as exc:
        logging.error(f"[API] ❌ Failed checking master max increments for {ticker}: {exc}")
        # Fallback to in-memory state
        master_state = positions_state.get("master", {})
        master_count = master_state.get(ticker, 0)
        max_inc = max_increments.get(ticker, max_increments_default)
        is_blocked = master_count >= max_inc
        return is_blocked, master_count, max_inc


def is_user_asset_disabled(
    uni_id: Optional[str],
    ticker: str,
    api_base_url: str,
    account_id: Optional[int] = None,
) -> bool:
    """
    True if this user opted out of trading this ticker (user_disabled_assets row).
    Resolves uni_id from account_id via PHP when uni_id is missing from bot config.
    """
    if not uni_id and not account_id:
        return False
    import requests

    t = (ticker or "").upper()
    if not t:
        return False
    # Short positions use ticker_SHORT in state; DB stores base ticker only
    if t.endswith("_SHORT"):
        t = t[: -len("_SHORT")]

    try:
        url = f"{api_base_url}/flask/check_user_asset_disabled.php"
        params: Dict[str, Any] = {"ticker": t}
        if uni_id:
            params["uni_id"] = uni_id
        if account_id is not None:
            params["account_id"] = str(int(account_id))
        resp = requests.get(url, params=params, timeout=10)
        resp.raise_for_status()
        result = resp.json()
        if not result.get("success"):
            return False
        return bool(result.get("disabled"))
    except Exception as exc:
        logging.error(f"[API] ❌ Failed user_disabled_assets check for {uni_id} {t}: {exc}")
        return False


def _capital_session_error_result(api: Any) -> Dict[str, Any]:
    """
    When get_account_info (or similar) returns falsy, return a dict for the webhook
    execution summary so main.py can log to capital_api_logs and not mis-count
    `accounts_executed` (return None skips details entirely -- bad for 401/403).
    """
    status = getattr(api, "_last_login_status_code", None)
    if status == 429:
        return {
            "error": "rate_limited",
            "message": "Capital.com API rate limited (429). Slow down requests — try again in a few minutes.",
        }
    if status == 401:
        return {
            "error": "invalid_api_key",
            "http_status": 401,
            "message": "Capital.com rejected credentials (HTTP 401, e.g. error.invalid.api.key).",
        }
    if status is not None:
        return {
            "error": "login_failed",
            "http_status": int(status),
            "message": f"Could not open Capital.com session (HTTP {status}).",
        }
    return {
        "error": "login_failed",
        "http_status": None,
        "message": "Could not get account info (login or session failed).",
    }


def handle_add(
    account_name: str,
    account_config: Dict[str, Any],
    ticker: str,
    price: Optional[float],
    capital_api_enabled: bool,
    capital_api_cls: Any,
    positions_state: Dict[str, Dict[str, int]],
    entry_prices: Dict[str, Dict[str, list]],
    state_lock: Any,
    db_get_position_count: callable,
    db_insert_position: callable,
    db_update_account_balance: callable,
    db_insert_trading_transaction: callable,
    max_increments: Dict[str, int],
    max_increments_default: int,
    base_sizes: Dict[str, float],
    base_size_default: float,
    api_base_url: str,
    db_update_session_callback: Optional[callable] = None,
    strategy: Optional[str] = None,
):
    """
    Handle ADD operation - place a new position.
    """
    logging.info(f"[{account_name}] 🔎 Processing ADD for {ticker}")
    if not capital_api_enabled:
        logging.warning(f"[{account_name}] ⚠️ Capital API is disabled - cannot process ADD")
        return None
    
    api = capital_api_cls(
        account_config["api_key"],
        account_config["identifier"],
        account_config["password"],
        account_config.get("demo", False),
        account_name=account_name,
        cst=account_config.get("cst"),
        security_token=account_config.get("x_security_token"),
        session_last_used_at=account_config.get("session_last_used_at"),
        account_id=account_config.get("id"),
        db_update_session_callback=db_update_session_callback,
    )
    account_info = api.get_account_info(db_update_account_balance=db_update_account_balance)
    if not account_info:
        err = _capital_session_error_result(api)
        if err.get("error") == "rate_limited":
            logging.warning(f"[{account_name}] ⚠️ Capital.com rate limited (429) — slow down requests")
        else:
            logging.error(f"[{account_name}] ❌ Could not get account info (login may have failed)")
        return err
    logging.info(f"[{account_name}] ✅ Logged in successfully for {ticker}")

    uni_id = account_config.get("uni_id")
    account_id = account_config.get("id")
    aid = int(account_id) if account_id is not None else None
    if is_user_asset_disabled(uni_id, ticker, api_base_url, account_id=aid):
        logging.warning(
            f"[{account_name}] 🚫 User disabled asset {ticker} (uni_id={uni_id}, account_id={aid}) — skipping ADD"
        )
        return {"status": "user asset disabled"}

    available = account_info.get("available", 0.0)
    capital = available
    total_balance = account_info.get("balance", 0.0)
    upl = account_info.get("unrealized_pnl") or account_info.get("profitLoss", 0.0)

    with state_lock:
        # Check if master account (account_id=1) has reached max increments
        # If yes, block ALL accounts from placing orders for this ticker
        is_blocked, master_count, max_inc = is_master_at_max_increments(
            ticker, api_base_url, max_increments, max_increments_default, positions_state
        )
        if is_blocked:
            logging.warning(
                f"[{account_name}] 🚫 MAX INCREMENTS REACHED: Blocking order for {ticker} — "
                f"Master account (account_id=1) at {master_count}/{max_inc} increments"
            )
            return {"status": "max increments reached"}

        account_positions = positions_state.setdefault(account_name, {})
        db_count = db_get_position_count(account_name, ticker)
        in_memory_count = account_positions.get(ticker, 0)
        # Never regress: if DB returns 0 (e.g. API error) but we already have increments in memory, use memory
        # so we don't show "FIRST POSITION" again after 2–3 increments without any exit
        current_count = max(db_count, in_memory_count)
        if db_count < in_memory_count:
            logging.warning(
                "[%s] 📊 Position count: DB=%s, in-memory=%s for %s — using max to avoid duplicate FIRST alert",
                account_name, db_count, in_memory_count, ticker
            )
        account_positions[ticker] = current_count

        new_increment = current_count + 1
        if new_increment > max_inc:
            logging.warning(f"[{account_name}] ⚠️ Max increments reached for {ticker} ({new_increment}/{max_inc})")
            return {"status": "max increments reached"}

        base_size = base_sizes.get(ticker, base_size_default)
        scale_factor = capital / 1000.0
        size = base_size * scale_factor

        status_code, result = api.place_order(ticker, "BUY", size)
        logging.info(f"[{account_name}] 📝 place_order BUY response status={status_code} payload={result}")

        if status_code in (200, 201):
            account_positions[ticker] = new_increment

            fill_deal_id, fill_level, fill_upl = api.resolve_market_order_fill(result, ticker)
            display_price = float(fill_level) if fill_level else (float(price) if price is not None else 0.0)
            display_upl = float(fill_upl) if fill_upl is not None else 0.0

            db_insert_position(
                account_name,
                ticker,
                price=display_price,
                unrealized_pnl=display_upl,
                deal_id=fill_deal_id,
                side="BUY",
                strategy=strategy,
            )

            # Insert trading transaction for Entry (market order fill)
            db_insert_trading_transaction(
                account_name=account_name,
                transaction_type="entry",
                ticker=ticker,
                price=display_price,
                size=size,
                increment=new_increment,
                side="BUY",
                deal_id=fill_deal_id,
                unrealized_pnl=display_upl,
                strategy=strategy,
            )

            if ticker not in entry_prices[account_name]:
                entry_prices[account_name][ticker] = []
            entry_prices[account_name][ticker].append({
                "price": display_price,
                "size": size,
                "time": datetime.now().strftime('%H:%M:%S')
            })

            # Telegram message ONLY for master with your style
            if account_name == "master":
                if new_increment == 1:
                    emoji = "🟢"
                    title = "FIRST POSITION"
                else:
                    emoji = "🔵"
                    title = f"INCREMENT #{new_increment}"

                max_bar = max_increments.get(ticker, max_increments_default)
                price_str = f"\n💲 Price: ${display_price:,.2f}" if display_price else ""

                msg = (
                    f"{emoji} <b>{title}</b>\n"
                    f"📊 Asset: {ticker}\n"
                    f"💰 Size: {size:.4f} (FIXED)\n"
                    f"📈 Progression: {new_increment}/{max_bar}\n"
                    f"🏦 Account: {account_name}\n"
                    f"💵 Available Capital: ${capital:,.2f}\n"
                    f"💰 Total Balance: ${total_balance:,.2f}"
                    f"{price_str}"
                )
                tg_send(msg)

            return {
                "result": result,
                "capital": capital,
                "size": size,
                "increment": new_increment,
                "price": display_price,
                "deal_id": fill_deal_id,
            }
        else:
            logging.error(f"[{account_name}] ❌ place_order failed: {status_code} {result}")

    return None


def handle_sell(
    account_name: str,
    account_config: Dict[str, Any],
    ticker: str,
    price: Optional[float],
    capital_api_enabled: bool,
    capital_api_cls: Any,
    positions_state: Dict[str, Dict[str, int]],
    entry_prices: Dict[str, Dict[str, list]],
    state_lock: Any,
    db_get_position_count: callable,
    db_insert_position: callable,
    db_update_account_balance: callable,
    db_insert_trading_transaction: callable,
    max_increments: Dict[str, int],
    max_increments_default: int,
    base_sizes: Dict[str, float],
    base_size_default: float,
    api_base_url: str,
    db_update_session_callback: Optional[callable] = None,
    strategy: Optional[str] = None,
):
    """
    Handle SELL operation - open a new short position.
    Uses ticker key ticker + "_SHORT" for state and DB so long/short are tracked separately.
    """
    ticker_short = ticker + "_SHORT"
    logging.info(f"[{account_name}] 🔎 Processing SELL (short) for {ticker}")
    if not capital_api_enabled:
        logging.warning(f"[{account_name}] ⚠️ Capital API is disabled - cannot process SELL")
        return None

    api = capital_api_cls(
        account_config["api_key"],
        account_config["identifier"],
        account_config["password"],
        account_config.get("demo", False),
        account_name=account_name,
        cst=account_config.get("cst"),
        security_token=account_config.get("x_security_token"),
        session_last_used_at=account_config.get("session_last_used_at"),
        account_id=account_config.get("id"),
        db_update_session_callback=db_update_session_callback,
    )
    account_info = api.get_account_info(db_update_account_balance=db_update_account_balance)
    if not account_info:
        err = _capital_session_error_result(api)
        if err.get("error") == "rate_limited":
            logging.warning(f"[{account_name}] ⚠️ Capital.com rate limited (429) — slow down requests")
        else:
            logging.error(f"[{account_name}] ❌ Could not get account info (login may have failed)")
        return err
    logging.info(f"[{account_name}] ✅ Logged in successfully for SELL {ticker}")

    uni_id = account_config.get("uni_id")
    account_id = account_config.get("id")
    aid = int(account_id) if account_id is not None else None
    if is_user_asset_disabled(uni_id, ticker, api_base_url, account_id=aid):
        logging.warning(
            f"[{account_name}] 🚫 User disabled asset {ticker} (uni_id={uni_id}, account_id={aid}) — skipping SELL"
        )
        return {"status": "user asset disabled"}

    available = account_info.get("available", 0.0)
    capital = available
    total_balance = account_info.get("balance", 0.0)

    with state_lock:
        is_blocked, master_count, max_inc = is_master_at_max_increments(
            ticker_short, api_base_url, max_increments, max_increments_default, positions_state
        )
        if is_blocked:
            logging.warning(
                f"[{account_name}] 🚫 MAX INCREMENTS REACHED: Blocking SELL for {ticker} — "
                f"Master at {master_count}/{max_inc} short increments"
            )
            return {"status": "max increments reached"}

        account_positions = positions_state.setdefault(account_name, {})
        db_count = db_get_position_count(account_name, ticker_short)
        in_memory_count = account_positions.get(ticker_short, 0)
        current_count = max(db_count, in_memory_count)
        if db_count < in_memory_count:
            logging.warning(
                "[%s] 📊 Short position count: DB=%s, in-memory=%s for %s — using max",
                account_name, db_count, in_memory_count, ticker
            )
        account_positions[ticker_short] = current_count

        new_increment = current_count + 1
        if new_increment > max_inc:
            logging.warning(f"[{account_name}] ⚠️ Max increments reached for short {ticker} ({new_increment}/{max_inc})")
            return {"status": "max increments reached"}

        base_size = base_sizes.get(ticker, base_size_default)
        scale_factor = capital / 1000.0
        size = base_size * scale_factor

        status_code, result = api.place_order(ticker, "SELL", size)
        logging.info(f"[{account_name}] 📝 place_order SELL response status={status_code} payload={result}")

        if status_code in (200, 201):
            account_positions[ticker_short] = new_increment

            fill_deal_id, fill_level, fill_upl = api.resolve_market_order_fill(result, ticker)
            display_price = float(fill_level) if fill_level else (float(price) if price is not None else 0.0)
            display_upl = float(fill_upl) if fill_upl is not None else 0.0

            db_insert_position(
                account_name,
                ticker_short,
                price=display_price,
                unrealized_pnl=display_upl,
                deal_id=fill_deal_id,
                side="SELL",
                strategy=strategy,
            )

            db_insert_trading_transaction(
                account_name=account_name,
                transaction_type="entry",
                ticker=ticker_short,
                price=display_price,
                size=size,
                increment=new_increment,
                side="SELL",
                deal_id=fill_deal_id,
                unrealized_pnl=display_upl,
                strategy=strategy,
            )

            if ticker_short not in entry_prices[account_name]:
                entry_prices[account_name][ticker_short] = []
            entry_prices[account_name][ticker_short].append({
                "price": display_price,
                "size": size,
                "time": datetime.now().strftime('%H:%M:%S')
            })

            if account_name == "master":
                if new_increment == 1:
                    emoji = "🟠"
                    title = "FIRST SHORT"
                else:
                    emoji = "🔶"
                    title = f"SHORT INCREMENT #{new_increment}"
                max_bar = max_increments.get(ticker, max_increments_default)
                price_str = f"\n💲 Price: ${display_price:,.2f}" if display_price else ""
                msg = (
                    f"{emoji} <b>{title}</b>\n"
                    f"📊 Asset: {ticker} (SHORT)\n"
                    f"💰 Size: {size:.4f} (FIXED)\n"
                    f"📉 Progression: {new_increment}/{max_bar}\n"
                    f"🏦 Account: {account_name}\n"
                    f"💵 Available Capital: ${capital:,.2f}\n"
                    f"💰 Total Balance: ${total_balance:,.2f}"
                    f"{price_str}"
                )
                tg_send(msg)

            return {
                "result": result,
                "capital": capital,
                "size": size,
                "increment": new_increment,
                "price": display_price,
                "deal_id": fill_deal_id,
            }
        else:
            logging.error(f"[{account_name}] ❌ place_order SELL failed: {status_code} {result}")

    return None


def handle_exit(
    account_name: str,
    account_config: Dict[str, Any],
    ticker: str,
    price: Optional[float],
    capital_api_enabled: bool,
    capital_api_cls: Any,
    positions_state: Dict[str, Dict[str, int]],
    entry_prices: Dict[str, Dict[str, list]],
    state_lock: Any,
    db_get_position_count: callable,
    db_delete_position: callable,
    db_insert_trade: callable,
    db_update_account_balance: callable,
    db_insert_trading_transaction: callable,
    db_update_session_callback: Optional[callable] = None,
    db_delete_position_by_deal_id: Optional[callable] = None,
    direction_filter: Optional[str] = None,
    strategy: Optional[str] = None,
):
    """
    Handle EXIT operation - close positions for a ticker.
    direction_filter: None = close all (for long-only / non-forex pairs), "BUY" = close all long, "SELL" = close all short.
    """
    exit_label = "EXIT (close all)"
    if direction_filter == "BUY":
        exit_label = "Close all long"
    elif direction_filter == "SELL":
        exit_label = "Close all short"
    logging.info(f"[{account_name}] 🚪 Processing {exit_label} for {ticker}")
    if not capital_api_enabled:
        logging.warning(f"[{account_name}] ⚠️ Capital API is disabled - cannot process EXIT")
        return None
    
    api = capital_api_cls(
        account_config["api_key"],
        account_config["identifier"],
        account_config["password"],
        account_config.get("demo", False),
        account_name=account_name,
        cst=account_config.get("cst"),
        security_token=account_config.get("x_security_token"),
        session_last_used_at=account_config.get("session_last_used_at"),
        account_id=account_config.get("id"),
        db_update_session_callback=db_update_session_callback,
    )
    positions = api.get_positions()
    st = getattr(api, "_last_login_status_code", None)
    if st == 429:
        logging.warning(f"[{account_name}] ⚠️ Capital.com rate limited (429) — slow down requests")
        return {
            "error": "rate_limited",
            "message": "Capital.com API rate limited (429). Slow down requests — try again in a few minutes.",
        }
    if st == 401 or st == 403:
        logging.error(
            f"[{account_name}] ❌ Session/auth failed (HTTP {st}) for {exit_label} — check API key and credentials"
        )
        return _capital_session_error_result(api)
    logging.info(f"[{account_name}] ✅ Logged in successfully for {exit_label} {ticker}")
    # Normalize ticker to base symbol so "GBPCHF_SHORT" -> "GBPCHF"; API returns epic like "GBP-CHF" or "IX.D.GBPJPY.DAILY.IP"
    ticker_base = ticker.replace("_SHORT", "").replace("_LONG", "").strip().upper()
    matching = []
    for pos in positions:
        epic = pos.get("market", {}).get("epic", "")
        epic_norm = epic.replace("-", "").replace(".", "").upper() if epic else ""
        # Match: exact, or epic contains ticker (e.g. IX.D.GBPJPY.DAILY.IP), or ticker contains epic
        if not epic_norm:
            continue
        if (epic_norm != ticker_base
                and not epic_norm.startswith(ticker_base)
                and not ticker_base.startswith(epic_norm)
                and ticker_base not in epic_norm):
            continue
        pos_direction = (pos.get("position", {}) or {}).get("direction") or pos.get("direction")
        if pos_direction is not None:
            pos_direction = str(pos_direction).upper()
        if direction_filter is not None and pos_direction != direction_filter:
            continue
        matching.append(pos)

    if not matching:
        epics_seen = [p.get("market", {}).get("epic", "") for p in positions[:10]]
        dirs_seen = [(p.get("market", {}).get("epic", ""), (p.get("position", {}) or {}).get("direction") or p.get("direction")) for p in positions[:10]]
        logging.warning(
            f"[{account_name}] ⚠️ {exit_label} ignored — no matching positions open for {ticker} "
            f"(ticker_base={ticker_base}, direction_filter={direction_filter}, positions_count={len(positions)}, sample_epics={epics_seen[:5]}, sample_directions={dirs_seen[:5]})"
        )
        return {"status": "no positions to close"}

    account_info = api.get_account_info(db_update_account_balance=db_update_account_balance)
    capital = float(account_info.get("balance", 0.0)) if account_info else 0.0

    closed_positions = []
    total_pnl = 0.0
    failed_closes = 0

    calculated_pnl = 0.0
    exit_price = price

    if exit_price is None or exit_price == 0:
        try:
            market_info = api.get_market_info(ticker_base)
            if market_info and "snapshot" in market_info:
                exit_price = float(market_info["snapshot"].get("bid", 0))
        except Exception as e:
            logging.warning(f"[{account_name}] ⚠️ Could not get market price: {e}")

    ticker_short = ticker_base + "_SHORT"
    entry_keys_to_use = [ticker_base, ticker_short] if direction_filter is None else ([ticker_base] if direction_filter == "BUY" else [ticker_short])
    with state_lock:
        for ek in entry_keys_to_use:
            if ek in entry_prices.get(account_name, {}) and entry_prices[account_name][ek]:
                for entry in entry_prices[account_name][ek]:
                    ep = entry["price"]
                    es = entry["size"]
                    if ep > 0 and (exit_price or 0) > 0:
                        is_short = ek == ticker_short
                        calculated_pnl += (ep - exit_price) * es if is_short else (exit_price - ep) * es

    for pos in matching:
        position_node = pos.get("position", {}) or {}
        deal_id = position_node.get("dealId")
        if deal_id:
            # Capital.com API uses "upl" (unrealized profit/loss) in the position object
            # According to Capital.com docs: position.upl contains the PnL value
            raw_api_pnl = position_node.get("upl")
            
            try:
                api_pnl = float(raw_api_pnl) if raw_api_pnl is not None else 0.0
            except (TypeError, ValueError):
                logging.warning(
                    "[%s] ⚠️ Could not convert upl to float: %s (type: %s), using 0.0",
                    account_name,
                    raw_api_pnl,
                    type(raw_api_pnl).__name__
                )
                api_pnl = 0.0

            # Log position data for debugging
            logging.info(
                "[%s] 🔍 Position data before close: deal=%s, upl=%.2f, api_pnl=%.2f",
                account_name,
                deal_id,
                raw_api_pnl if raw_api_pnl is not None else 0.0,
                api_pnl,
            )
            
            status_code, close_result = api.close_position(deal_id)
            logging.info(
                "[%s] 📝 close_position deal=%s status=%s payload=%s api_pnl=%.2f",
                account_name,
                deal_id,
                status_code,
                close_result,
                api_pnl,
            )
            if status_code in (200, 201):
                closed_positions.append({"dealReference": deal_id})
                total_pnl += api_pnl
                if db_delete_position_by_deal_id is not None and deal_id:
                    try:
                        db_delete_position_by_deal_id(account_name, str(deal_id))
                    except Exception as exc:  # noqa: BLE001
                        logging.warning(
                            "[%s] ⚠️ Could not delete position row for deal_id=%s: %s",
                            account_name,
                            deal_id,
                            exc,
                        )
            else:
                failed_closes += 1
                logging.error(f"[{account_name}] ❌ Failed to close: {close_result}")

    # Only insert a trade when at least one position was actually closed (prevents duplicate PNL)
    if len(closed_positions) == 0:
        logging.warning(
            f"[{account_name}] ⚠️ No positions were closed for {ticker} — skipping trade insert (possible duplicate EXIT or already closed)"
        )
        return {
            "status": "no positions to close",
            "message": "No positions were closed (possible duplicate EXIT or already closed)",
        }

    # Primary PNL is from Capital.com position.upl; calculated_pnl is only a fallback when no position was closed and total_pnl is 0.
    if total_pnl == 0.0 and calculated_pnl != 0.0:
        logging.info(f"[{account_name}] Using calculated_pnl fallback (no API PnL) for {ticker}")
        total_pnl = calculated_pnl

    keys_to_clear = [ticker_base, ticker_short] if direction_filter is None else ([ticker_base] if direction_filter == "BUY" else [ticker_short])
    previous_increment = 0
    with state_lock:
        account_positions = positions_state.setdefault(account_name, {})
        for k in keys_to_clear:
            previous_increment += db_get_position_count(account_name, k)
            if k in account_positions:
                del account_positions[k]
            if account_name in entry_prices and k in entry_prices[account_name]:
                del entry_prices[account_name][k]

    pnl_percentage = (total_pnl / capital * 100.0) if capital else 0.0

    closed_count = len(closed_positions) if closed_positions else previous_increment
    if closed_count <= 0 and previous_increment > 0:
        closed_count = previous_increment

    final_price = exit_price if exit_price is not None else 0.0

    # Idempotency: comma-separated sorted deal IDs so same set cannot be inserted twice
    deal_ids_str = ",".join(sorted(p.get("dealReference") for p in closed_positions if p.get("dealReference")))

    trade_side = None
    if direction_filter == "BUY":
        trade_side = "LONG"
    elif direction_filter == "SELL":
        trade_side = "SHORT"

    for k in keys_to_clear:
        db_delete_position(account_name, k)
    db_insert_trade(
        account_name,
        ticker_base,
        total_pnl,
        pnl_percentage,
        closed_count,
        final_price,
        deal_ids=deal_ids_str,
        strategy=strategy,
        side=trade_side,
    )
    
    # Insert trading transaction for Exit
    db_insert_trading_transaction(
        account_name=account_name,
        transaction_type="exit",
        ticker=ticker_base,
        price=final_price,
        pnl=total_pnl,
        side=trade_side,
        deal_id=deal_ids_str if deal_ids_str else None,
        strategy=strategy,
    )

    # Telegram message ONLY for master (style like yours)
    if account_name == "master":
        price_str = f"\n💲 Exit Price: ${price:,.2f}" if price is not None else ""
        msg = (
            f"🔴 <b>{exit_label} ({len(closed_positions)} Positions Closed)</b>\n"
            f"📊 Asset: {ticker_base}\n"
            f"💰 PNL: ${total_pnl:.2f} ({pnl_percentage:+.1f}%)\n"
            f"🏦 Account: {account_name}\n"
            f"💵 Capital: ${capital:,.2f}"
            f"{price_str}"
        )
        if failed_closes > 0:
            msg += f"\n⚠️ Failed to close: {failed_closes}"
        tg_send(msg)

    return {
        "result": {"closed": closed_positions, "failed": failed_closes, "pnl": total_pnl},
        "capital": capital,
        "pnl": total_pnl,
        "percentage": round(pnl_percentage, 1),
        "price": final_price
    }

