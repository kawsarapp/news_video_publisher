#!/usr/bin/env python3
"""Safely save Cloudflare R2 Access Key ID and Secret Access Key into local `.env`."""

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

    access_key = input("Paste R2 Access Key ID: ").strip()
    secret_key = getpass.getpass("Paste R2 Secret Access Key (input hidden): ").strip()
    if not access_key or not secret_key:
        raise SystemExit("[ERROR] Both Access Key ID and Secret Access Key are required.")

    content = env_path.read_text(encoding="utf-8")
    content = _upsert_env(content, "R2_ACCESS_KEY_ID", access_key)
    content = _upsert_env(content, "R2_SECRET_ACCESS_KEY", secret_key)
    env_path.write_text(content, encoding="utf-8")
    print("[OK] Saved R2 credentials to local .env (gitignored).")


if __name__ == "__main__":
    main()
