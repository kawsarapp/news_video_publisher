"""Async Telegram long-polling admin bot for Kill Switch & live status."""

from __future__ import annotations

import asyncio

import httpx
import structlog
from redis.asyncio import Redis

from publisher.config import Settings
from publisher.notifications.telegram import send_telegram_alert
from publisher.notifications.telegram_commands import parse_admin_command
from publisher.queue.worker import KILL_SWITCH_KEY

logger = structlog.get_logger(__name__)


async def run_telegram_admin_bot(settings: Settings) -> None:
    """Poll Telegram Bot API for admin commands (/pause, /resume, /status)."""
    if not settings.telegram_bot_token or not settings.telegram_admin_chat_id:
        raise RuntimeError(
            "TELEGRAM_BOT_TOKEN and TELEGRAM_ADMIN_CHAT_ID must be set in .env"
        )

    redis = Redis.from_url(settings.redis_url)
    base_url = f"https://api.telegram.org/bot{settings.telegram_bot_token}"
    offset = 0
    logger.info("telegram_admin_bot_started", admin_chat_id=settings.telegram_admin_chat_id)

    try:
        async with httpx.AsyncClient(timeout=40.0) as client:
            while True:
                try:
                    resp = await client.get(
                        f"{base_url}/getUpdates",
                        params={"offset": offset, "timeout": 25},
                    )
                    resp.raise_for_status()
                    updates = resp.json().get("result", [])
                    for upd in updates:
                        offset = max(offset, int(upd["update_id"]) + 1)
                        msg = upd.get("message") or {}
                        chat_id = str((msg.get("chat") or {}).get("id", ""))
                        text = str(msg.get("text") or "")
                        if not text:
                            continue

                        action = parse_admin_command(
                            text=text,
                            sender_chat_id=chat_id,
                            admin_chat_id=settings.telegram_admin_chat_id,
                        )
                        if action == "unauthorized":
                            logger.warning("telegram_unauthorized_sender", chat_id=chat_id)
                            continue

                        if action == "pause":
                            await redis.set(KILL_SWITCH_KEY, "1")
                            reply = "KILL SWITCH ACTIVE: All upload workers are PAUSED."
                        elif action == "resume":
                            await redis.delete(KILL_SWITCH_KEY)
                            reply = "KILL SWITCH CLEARED: Upload workers are RUNNING."
                        elif action == "status":
                            paused = await redis.get(KILL_SWITCH_KEY)
                            state = "PAUSED" if paused in (b"1", "1") else "RUNNING"
                            reply = (
                                f"Status: {state}\n"
                                f"DRY_RUN: {settings.dry_run}\n"
                                f"AI: {settings.ai_provider} ({settings.ai_model})"
                            )
                        else:
                            reply = "Commands: /status, /pause, /resume"

                        await send_telegram_alert(
                            bot_token=settings.telegram_bot_token,
                            chat_id=settings.telegram_admin_chat_id,
                            message=reply,
                        )
                except (httpx.HTTPError, OSError, ValueError) as exc:
                    logger.error("telegram_poll_error", error=str(exc))
                    await asyncio.sleep(5.0)
    finally:
        await redis.aclose()
