#!/usr/bin/env python3
"""Safely save Telegram Bot Token and Admin Chat ID into local `.env`."""

from __future__ import annotations

import getpass
import re
from pathlib import Path


def _upsert_env(content: str, key: str, value: str) -> str:
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    line = f"{key}={value}"
    if pattern.search(content):
        return pattern.sub(lambda _m: line, content, count=1)
    return content.rstrip() + f"\n{line}\n"


def main() -> None:
    env_path = Path("./.env")
    if not env_path.is_file():
        raise SystemExit("[ERROR] .env file not found. Run ./scripts/setup.sh first.")

    chat_id = input("Paste Telegram Admin Chat ID: ").strip()
    bot_token = getpass.getpass("Paste Telegram Bot Token (input hidden): ").strip()
    if not chat_id or not bot_token:
        raise SystemExit("[ERROR] Both Admin Chat ID and Bot Token are required.")

    content = env_path.read_text(encoding="utf-8")
    content = _upsert_env(content, "TELEGRAM_ADMIN_CHAT_ID", chat_id)
    content = _upsert_env(content, "TELEGRAM_BOT_TOKEN", bot_token)
    env_path.write_text(content, encoding="utf-8")
    print("[OK] Saved Telegram admin credentials to local .env (gitignored).")


if __name__ == "__main__":
    main()
