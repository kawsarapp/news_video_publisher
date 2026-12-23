"""Signed HMAC-SHA256 webhook dispatcher for WordPress / News Portal auto-embedding."""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any

import httpx
import structlog

logger = structlog.get_logger(__name__)


def sign_webhook_payload(payload_bytes: bytes, secret: str) -> str:
    """Compute hex HMAC-SHA256 signature for verifying webhook authenticity."""
    return hmac.new(secret.encode("utf-8"), payload_bytes, hashlib.sha256).hexdigest()


async def dispatch_portal_webhook(
    *,
    webhook_url: str,
    webhook_secret: str,
    payload: dict[str, Any],
    timeout_seconds: float = 15.0,
) -> bool:
    """Send newly published video metadata & YouTube/FB URLs to WordPress or custom portal."""
    if not webhook_url.strip():
        return False

    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json; charset=utf-8"}
    if webhook_secret:
        headers["X-NVP-Signature"] = f"sha256={sign_webhook_payload(body_bytes, webhook_secret)}"

    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(webhook_url.strip(), headers=headers, content=body_bytes)
            resp.raise_for_status()
        logger.info("portal_webhook_delivered", url=webhook_url)
        return True
    except (httpx.HTTPError, OSError) as exc:
        logger.error("portal_webhook_failed", url=webhook_url, error=str(exc))
        return False
