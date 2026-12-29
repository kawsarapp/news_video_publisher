"""Lightweight Telegram admin control command parser (for Kill Switch)."""

from __future__ import annotations

from typing import Literal

AdminCommand = Literal["pause", "resume", "status", "unknown", "unauthorized"]


def parse_admin_command(*, text: str, sender_chat_id: str, admin_chat_id: str) -> AdminCommand:
    """Strictly authorize admin chat ID before honoring `/pause`, `/resume`, or `/status`."""
    if not admin_chat_id or str(sender_chat_id).strip() != str(admin_chat_id).strip():
        return "unauthorized"

    cmd = text.strip().split(maxsplit=1)[0].lower() if text.strip() else ""
    if cmd == "/pause":
        return "pause"
    if cmd == "/resume":
        return "resume"
    if cmd == "/status":
        return "status"
    return "unknown"
