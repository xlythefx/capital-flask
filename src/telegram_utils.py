import logging
import os
from typing import Optional, Dict, Any

import requests

# Configuration (inline - removed config.py dependency)
TELEGRAM_NOTIFICATIONS_ENABLED = True

# These values are loaded from database in main.py
# They will be imported from main module after initialization
TELEGRAM_TOKEN = None
TELEGRAM_CHAT_ID = None
AUTHORIZED_USER_ID = None

logger = logging.getLogger(__name__)


def _log_skip(reason: str) -> None:
    logger.debug("Telegram send skipped (%s)", reason)


def tg_send(text: str, reply_markup: Optional[Dict[str, Any]] = None, chat_id: Optional[str] = None) -> None:
    if not TELEGRAM_NOTIFICATIONS_ENABLED or not TELEGRAM_TOKEN:
        _log_skip("disabled or token missing")
        return

    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    payload: Dict[str, Any] = {
        "chat_id": chat_id if chat_id else TELEGRAM_CHAT_ID,
        "text": text,
        "parse_mode": "HTML",
    }
    if reply_markup:
        payload["reply_markup"] = reply_markup

    try:
        resp = requests.post(url, json=payload, timeout=15)
        logger.info("📤 Telegram sent: %s", resp.status_code)
    except Exception as exc:  # pragma: no cover - best-effort logging
        logger.error("❌ Telegram error: %s", exc)


def tg_doc(path: str, caption: Optional[str] = None, chat_id: Optional[str] = None) -> None:
    if not TELEGRAM_NOTIFICATIONS_ENABLED or not TELEGRAM_TOKEN:
        _log_skip("disabled or token missing")
        return

    try:
        with open(path, "rb") as handle:
            files = {"document": (os.path.basename(path), handle)}
            data = {
                "chat_id": chat_id if chat_id else AUTHORIZED_USER_ID,
                "caption": caption or "",
                "parse_mode": "HTML",
            }
            resp = requests.post(
                f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendDocument",
                data=data,
                files=files,
                timeout=60,
            )
            logger.info("📤 Telegram doc sent: %s", resp.status_code)
    except Exception as exc:  # pragma: no cover - best-effort logging
        logger.error("❌ Telegram doc error: %s", exc)


def tg_menu(version: str) -> None:
    keyboard = {
        "inline_keyboard": [
            [
                {"text": "💼 Status", "callback_data": "cmd_status"},
                {"text": "📊 Increments", "callback_data": "cmd_increments"},
            ],
            [
                {"text": "🔄 Sync", "callback_data": "cmd_sync"},
                {"text": "❓ Help", "callback_data": "cmd_help"},
            ],
        ]
    }
    tg_send(
        (
            "🤖 <b>BOT COMMANDS</b>\n\n"
            "💼 /status | 📊 /increments | 🔄 /sync\n"
            "📄 /accounts\n\n"
            f"<i>Version {version}</i>"
        ),
        reply_markup=keyboard,
        chat_id=AUTHORIZED_USER_ID,
    )

