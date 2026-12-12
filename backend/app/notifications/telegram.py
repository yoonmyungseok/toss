from __future__ import annotations

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Optional

import httpx

from app.config import settings

logger = logging.getLogger("toss_trader.telegram")

_last_error: Optional[str] = None
_last_error_at: Optional[datetime] = None
_last_ok_at: Optional[datetime] = None


def _is_telegram_configured() -> bool:
    return bool((settings.TELEGRAM_BOT_TOKEN or "").strip() and (settings.TELEGRAM_CHAT_ID or "").strip())


def _record_telegram_error(summary: str) -> None:
    global _last_error, _last_error_at
    _last_error = str(summary)[:240]
    _last_error_at = datetime.now(timezone.utc)
    logger.warning("Failed to send Telegram alert: %s", _last_error)


def _record_telegram_ok() -> None:
    global _last_error, _last_ok_at
    _last_error = None
    _last_ok_at = datetime.now(timezone.utc)


def get_telegram_health() -> Dict[str, Any]:
    """Return latest Telegram integration health and recent error summary."""
    configured = _is_telegram_configured()
    return {
        "configured": configured,
        "ok": configured and _last_error is None,
        "last_error": _last_error,
        "last_error_at": _last_error_at.isoformat() if _last_error_at else None,
        "last_ok_at": _last_ok_at.isoformat() if _last_ok_at else None,
    }


async def send_telegram(message: str) -> bool:
    """Send a Telegram notification if bot token and chat ID are configured."""
    if not _is_telegram_configured():
        logger.debug("Telegram not configured; skipping message: %s", message[:80])
        return False

    url = f"https://api.telegram.org/bot{settings.TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": settings.TELEGRAM_CHAT_ID,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(url, json=payload)
        if resp.status_code != 200:
            _record_telegram_error(f"HTTP {resp.status_code}: {resp.text[:160]}")
            return False
        try:
            body = resp.json()
            if isinstance(body, dict) and body.get("ok") is False:
                _record_telegram_error(f"API error: {body.get('description') or 'ok=false'}")
                return False
        except Exception:
            pass
        _record_telegram_ok()
        return True
    except Exception as exc:
        _record_telegram_error(f"{type(exc).__name__}: {exc}")
        return False
