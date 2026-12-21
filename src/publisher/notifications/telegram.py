"""Telegram Bot alert sender for live status updates and security incidents."""

from __future__ import annotations

import httpx
import structlog

logger = structlog.get_logger(__name__)


async def send_telegram_alert(
    *,
    bot_token: str,
    chat_id: str,
    message: str,
    timeout_seconds: float = 10.0,
) -> bool:
    """Send an operational or security alert to the admin Telegram chat.

    Returns False silently (with structured log) if credentials are unconfigured
    so alerts never crash the upload pipeline.
    """
    if not bot_token or not chat_id:
        logger.debug("telegram_alert_skipped_unconfigured")
        return False

    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message[:4000],
        "disable_web_page_preview": True,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(url, json=payload)
            resp.raise_for_status()
        return True
    except (httpx.HTTPError, OSError, ValueError) as exc:
        logger.error("telegram_alert_failed", error=str(exc))
        return False
