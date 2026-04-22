import logging
from datetime import datetime
from typing import Any, Callable, Dict, Optional

import requests
from .config import API_BASE_URL


class TelegramCommandHandler:
    def __init__(
        self,
        *,
        version: str,
        tg_send: Callable[..., None],
        tg_menu: Callable[[str], None],
        authorized_user_id: str,
        telegram_token: str,
        db_fetch_positions: Callable[[], Dict[str, Dict[str, int]]],
        db_fetch_account_balances: Callable[[], Dict[int, float]],
        accounts: Dict[str, Dict[str, Any]],
        positions_state: Dict[str, Dict[str, int]],
        state_lock: Any,
        capital_api_enabled: bool,
        capital_api_cls: Any,
        max_increments: Dict[str, int],
        max_increments_default: int,
        db_update_account_balance: Callable[[str, float], None],
        db_replace_positions: Callable[[str, Dict[str, int]], None],
    ) -> None:
        self.version = version
        self.tg_send = tg_send
        self.tg_menu = tg_menu
        self.authorized_user_id = str(authorized_user_id)
        self.telegram_token = telegram_token
        self.db_fetch_positions = db_fetch_positions
        self.db_fetch_account_balances = db_fetch_account_balances
        self.accounts = accounts
        self.accounts_by_id = {
            cfg.get("id"): name
            for name, cfg in accounts.items()
            if cfg.get("id") is not None
        }
        self.positions_state = positions_state
        self.state_lock = state_lock
        self.capital_api_enabled = capital_api_enabled
        self.capital_api_cls = capital_api_cls
        self.max_increments = max_increments
        self.max_increments_default = max_increments_default
        self.db_update_account_balance = db_update_account_balance
        self.db_replace_positions = db_replace_positions
        self.refresh_bot_callback = None  # Will be set from main.py if provided

        self._logger = logging.getLogger(__name__)

        self._command_map = {
            "/start": self.send_help,
            "/help": self.send_help,
            "/status": self.send_status,
            "/increments": self.send_increments,
            "/db_increments": self.send_db_increments,
            "/sync": self.perform_sync,
            "/accounts": self.send_accounts_snapshot,
            "/refresh": self.perform_refresh,
        }

        self._callback_map = {
            "cmd_status": self.send_status,
            "cmd_increments": self.send_increments,
            "cmd_sync": self.perform_sync,
            "cmd_help": self.send_help,
        }

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------
    def send_help(self, chat_id: Optional[str] = None) -> None:
        self.tg_menu(self.version)
        self._logger.info("✅ Help command executed")

    def send_status(self, chat_id: Optional[str] = None) -> None:
        message = self._build_status_message()
        self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def send_increments(self, chat_id: Optional[str] = None) -> None:
        snapshot = self.db_fetch_positions()
        if not snapshot:
            with self.state_lock:
                snapshot = {
                    name: {t: c for t, c in state.items() if c > 0}
                    for name, state in self.positions_state.items()
                }

        def render_progress(count: int, limit: int) -> str:
            filled = "🟢" * min(count, limit)
            empty = "⚪" * max(limit - count, 0)
            return filled + empty

        lines = ["📈 <b>ACTIVE INCREMENTS</b>"]
        any_active = False

        for name in sorted(self.accounts.keys()):
            account_state = snapshot.get(name, {})
            active = {t: c for t, c in account_state.items() if c > 0}
            status_parts = [f"🏦 <b>{name}</b>"]
            if not self.accounts[name].get("enabled", True):
                status_parts.append("🚫 Disabled")
            header = " ".join(status_parts)

            if active:
                any_active = True
                lines.append(header)
                for ticker in sorted(active.keys()):
                    count = active[ticker]
                    limit = self.max_increments.get(ticker, self.max_increments_default)
                    bars = render_progress(count, limit)
                    lines.append(f"  • {ticker}: {count}/{limit} {bars}")
            else:
                lines.append(f"{header}\n  No active increments")

        if not any_active:
            lines.append("\n✅ No active increments on any account")

        message = "\n".join(lines)
        self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def send_db_increments(self, chat_id: Optional[str] = None) -> None:
        try:
            url = f"{API_BASE_URL}/flask/fetch_positions.php"
            resp = requests.get(url, timeout=10)
            resp.raise_for_status()
            result = resp.json()
            
            if not result.get("success"):
                error_msg = result.get("error", "Unknown error")
                self.tg_send(f"⚠️ Failed to fetch positions: {error_msg}", chat_id=chat_id if chat_id else self.authorized_user_id)
                return
            
            rows = result.get("positions", [])

            if not rows:
                self.tg_send("📭 No rows in positions table.", chat_id=chat_id if chat_id else self.authorized_user_id)
                return
        except Exception as exc:
            self._logger.error(f"❌ Error fetching grouped positions: {exc}")
            self.tg_send(f"⚠️ Error fetching positions: {str(exc)}", chat_id=chat_id if chat_id else self.authorized_user_id)
            return

        def render_progress(count: int, limit: int) -> str:
            filled = "🟢" * min(count, limit)
            empty = "⚪" * max(limit - count, 0)
            return filled + empty

        lines = ["🗄️ <b>POSITIONS TABLE SNAPSHOT</b>"]
        for row in rows:
            account_id = row.get("account_id")
            ticker = row.get("ticker")
            count = int(row.get("position_count") or 0)
            account_name = self.accounts_by_id.get(account_id) if hasattr(self, "accounts_by_id") else None
            label = f"{account_name} (ID: {account_id})" if account_name else f"Account ID {account_id}"
            limit = self.max_increments.get(ticker, self.max_increments_default)
            bars = render_progress(count, limit)
            lines.append(f"🏦 {label} → {ticker}: {count}/{limit} {bars}")

        message = "\n".join(lines)
        self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def build_status_message(self) -> str:
        return self._build_status_message()

    def perform_sync(self, chat_id: Optional[str] = None) -> None:
        self._logger.info("🔄 Sync command received")
        if not self.capital_api_enabled:
            message = "🔄 <b>SYNC (MOCK MODE)</b> 🔒\n<i>(No Capital.com connection)</i>\n\n"
            with self.state_lock:
                for account_name in self.accounts.keys():
                    state = self.positions_state.get(account_name, {})
                    active = {tck: c for tck, c in state.items() if c > 0}
                    message += f"🏦 <b>{account_name}</b>\n"
                    if active:
                        for tck, count in sorted(active.items()):
                            max_inc = self.max_increments.get(tck, self.max_increments_default)
                            message += f"  • {tck}: {count}/{max_inc}\n"
                    else:
                        message += "  No active pyramids\n"
                message += "\n"
            message += f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)
            return

        message = "🔄 <b>SYNCING BOT STATE</b> 🔒\n<i>(Private - Only you can see this)</i>\n\n"
        for account_name, account_config in self.accounts.items():
            try:
                if not account_config.get("enabled", True):
                    message += f"🏦 <b>{account_name}</b>: Disabled\n\n"
                    continue
                api = self.capital_api_cls(
                    account_config["api_key"],
                    account_config["identifier"],
                    account_config["password"],
                    account_config.get("demo", False)
                )
                if not api.login():
                    message += f"🏦 <b>{account_name}</b>: Login failed\n\n"
                    continue
                info = api.get_account_info()
                if info and info.get("balance") is not None:
                    self.db_update_account_balance(account_name, info.get("balance"))

                positions = api.get_positions()
                positions_by_asset: Dict[str, Dict[str, any]] = {}
                for pos in positions:
                    epic = pos.get("market", {}).get("epic", "UNKNOWN")
                    # Normalize epic to ticker: "GBP-JPY" -> "GBPJPY", "TAO-USD" -> "TAOUSD"
                    ticker = epic.replace("-", "").upper() if "-" in epic else epic
                    
                    # Extract entry price from position (try multiple possible field names)
                    pos_node = pos.get("position", {}) or {}
                    entry_price = (
                        pos_node.get("openLevel") or 
                        pos_node.get("level") or 
                        pos.get("openLevel") or
                        pos.get("level") or
                        pos_node.get("entryLevel") or
                        pos.get("entryLevel") or
                        0.0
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
                    positions_by_asset[ticker]["deal_ids"].append(api.resolve_open_position_deal_id(pos))
                
                # Convert to old format for state (backward compatibility)
                state_positions = {ticker: data["count"] for ticker, data in positions_by_asset.items()}
                
                with self.state_lock:
                    self.positions_state[account_name] = state_positions.copy()
                self.db_replace_positions(account_name, positions_by_asset)

                message += f"🏦 <b>{account_name}</b>\n✅ Synced {len(positions)} positions\n\n"

            except Exception as exc:  # noqa: BLE001
                self._logger.error("[%s] ❌ Error in sync: %s", account_name, exc)
                message += f"🏦 <b>{account_name}</b>: Error - {str(exc)}\n\n"
                continue

        message += f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def send_accounts_snapshot(self, chat_id: Optional[str] = None) -> None:
        balances = self.db_fetch_account_balances()
        lines = ["🧾 <b>ACCOUNTS SNAPSHOT</b>"]

        for name in sorted(self.accounts.keys()):
            cfg = self.accounts[name]
            account_id = cfg.get("id")
            status = "✅ Enabled" if cfg.get("enabled", True) else "🚫 Disabled"
            mode = "🧪 Demo" if cfg.get("demo") else "💼 Live"
            email = cfg.get("identifier") or cfg.get("email")

            entry_lines = [
                f"{status} {mode}",
                f"🏷️ {name} (ID: {account_id if account_id is not None else '—'})",
            ]
            if email:
                entry_lines.append(f"📧 {email}")
            if account_id is not None and account_id in balances:
                entry_lines.append(f"💰 Balance: ${balances[account_id]:,.2f}")

            lines.append("\n".join(entry_lines))

        message = "\n\n".join(lines)
        self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def perform_refresh(self, chat_id: Optional[str] = None) -> None:
        """Refresh bot configuration (accounts and assets) from database."""
        self._logger.info("🔄 Refresh command received")
        
        if not self.refresh_bot_callback:
            message = "❌ Refresh functionality not available"
            self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)
            return
        
        try:
            success, msg, new_accounts = self.refresh_bot_callback()
            
            if success:
                message = f"✅ <b>BOT REFRESHED</b>\n\n{msg}\n\n"
                message += f"📊 Accounts: {len(self.accounts)}\n"
                message += f"📈 Assets: {len(self.max_increments)}\n"
                
                if new_accounts:
                    message += f"\n🆕 <b>New accounts detected:</b>\n"
                    for acc in new_accounts:
                        message += f"  • {acc}\n"
                
                message += f"\n⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            else:
                message = f"❌ <b>REFRESH FAILED</b>\n\n{msg}\n\n⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            
            self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)
        except Exception as exc:
            self._logger.error("❌ Error in refresh: %s", exc)
            message = f"❌ <b>REFRESH ERROR</b>\n\n{str(exc)}\n\n⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
            self.tg_send(message, chat_id=chat_id if chat_id else self.authorized_user_id)

    def handle_command(self, message: Dict[str, Any]) -> None:
        chat_id = message.get("chat", {}).get("id")
        user_id = str(message.get("from", {}).get("id"))
        text = (message.get("text") or "").strip()

        if user_id != self.authorized_user_id:
            self._logger.warning("⚠️ Unauthorized user ID: %s", user_id)
            return

        self._logger.info("📨 Received Telegram command from %s: %s", user_id, text)
        handler = self._command_map.get(text.lower())
        if handler:
            handler(chat_id)
        else:
            self.tg_send("❓ Unknown command.", chat_id=self.authorized_user_id)

    def handle_callback(self, callback_query: Dict[str, Any]) -> None:
        user_id = str(callback_query.get("from", {}).get("id"))
        if user_id != self.authorized_user_id:
            self._logger.warning("⚠️ Unauthorized callback from user ID: %s", user_id)
            return

        callback_id = callback_query.get("id")
        if callback_id:
            self._ack_callback(callback_id)

        data = callback_query.get("data", "")
        handler = self._callback_map.get(data)
        if handler:
            chat_id = callback_query.get("message", {}).get("chat", {}).get("id")
            handler(chat_id)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    def _ack_callback(self, callback_id: str) -> None:
        try:
            requests.post(
                f"https://api.telegram.org/bot{self.telegram_token}/answerCallbackQuery",
                json={"callback_query_id": callback_id},
                timeout=10,
            )
        except Exception:  # noqa: BLE001
            pass

    def _build_status_message(self) -> str:
        msg = "📊 <b>BOT STATUS</b> 🔒\n<i>(Private - Only you can see this)</i>\n\n"

        try:
            positions_snapshot = self.db_fetch_positions()
            if not positions_snapshot:
                positions_snapshot = self.positions_state
        except Exception as exc:  # noqa: BLE001
            self._logger.error("❌ Unable to load positions from DB for status: %s", exc)
            positions_snapshot = self.positions_state

        for account_name, account_config in self.accounts.items():
            try:
                if not account_config.get("enabled", True):
                    msg += f"🏦 <b>{account_name}</b>: Disabled\n\n"
                    continue

                if not self.capital_api_enabled:
                    state = positions_snapshot.get(account_name, {})
                    active = {tck: c for tck, c in state.items() if c > 0}
                    msg += (
                        f"🏦 <b>{account_name}</b> (mock mode)\n"
                        f"📊 Open Positions: {len(active)}\n"
                    )
                    if active:
                        msg += "Pyramid State:\n"
                        for tck, count in sorted(active.items()):
                            max_inc = self.max_increments.get(tck, self.max_increments_default)
                            bar = "🟢" * min(count, max_inc) + "⚪" * max(0, max_inc - count)
                            msg += f"  • {tck}: {count}/{max_inc} {bar}\n"
                    else:
                        msg += "  No active pyramids\n"

                    msg += "\n"
                    continue

                api = self.capital_api_cls(
                    account_config["api_key"],
                    account_config["identifier"],
                    account_config["password"],
                    account_config.get("demo", False)
                )
                if not api.login():
                    msg += f"🏦 <b>{account_name}</b>: Login failed\n\n"
                    continue

                info = api.get_account_info()
                if not info:
                    msg += f"🏦 <b>{account_name}</b>: Error getting account info\n\n"
                    continue

                bal = info.get("balance", 0.0)
                avail = info.get("available", 0.0)
                upl = info.get("profitLoss", 0.0)
                pos = api.get_positions()

                msg += (
                    f"🏦 <b>{account_name}</b>\n"
                    f"💰 Balance: ${bal:,.2f}\n"
                    f"💵 Available: ${avail:,.2f}\n"
                    f"📈 Unrealized P&L: ${upl:,.2f}\n"
                    f"📊 Open Positions: {len(pos)}\n\n"
                )

                state = positions_snapshot.get(account_name, {})
                active = {tck: c for tck, c in state.items() if c > 0}
                if active:
                    msg += "Pyramid State:\n"
                    for tck, count in sorted(active.items()):
                        max_inc = self.max_increments.get(tck, self.max_increments_default)
                        bar = "🟢" * min(count, max_inc) + "⚪" * max(0, max_inc - count)
                        msg += f"  • {tck}: {count}/{max_inc} {bar}\n"
                else:
                    msg += "  No active pyramids\n"

                msg += "\n"

            except Exception as exc:  # noqa: BLE001
                self._logger.error("[%s] ❌ status error: %s", account_name, exc)
                msg += f"🏦 <b>{account_name}</b>: Error - {exc}\n\n"

        msg += f"⏰ {datetime.now().strftime('%Y-%m-%d %H:%M:%S')}"
        return msg

