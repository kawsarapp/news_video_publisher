#!/usr/bin/env python3
"""Safely save Facebook Page ID and Page Access Token into local `.env`."""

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

    page_id = input("Paste Facebook Page ID: ").strip()
    token = getpass.getpass("Paste Facebook Page Access Token (input hidden): ").strip()
    if not page_id or not token:
        raise SystemExit("[ERROR] Both Page ID and Page Access Token are required.")

    content = env_path.read_text(encoding="utf-8")
    content = _upsert_env(content, "FACEBOOK_PAGE_ID", page_id)
    content = _upsert_env(content, "FACEBOOK_PAGE_ACCESS_TOKEN", token)
    env_path.write_text(content, encoding="utf-8")
    print("[OK] Saved Facebook Page credentials to local .env (gitignored).")


if __name__ == "__main__":
    main()
