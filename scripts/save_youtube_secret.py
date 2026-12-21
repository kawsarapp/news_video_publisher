#!/usr/bin/env python3
"""Safely prompt for Google OAuth Client Secret (hidden input) and write JSON."""

from __future__ import annotations

import getpass
import json
import os
from pathlib import Path

DEFAULT_CLIENT_ID = "1031718039200-490h448nod7c8f6gigohpkk655dtntkm.apps.googleusercontent.com"
DEFAULT_PROJECT_ID = "news-video-publisher"


def main() -> None:
    target = Path("./secrets/youtube_client_secret.json")
    target.parent.mkdir(parents=True, exist_ok=True)

    client_id = input(f"Client ID [{DEFAULT_CLIENT_ID}]: ").strip() or DEFAULT_CLIENT_ID
    client_secret = getpass.getpass("Paste Client Secret (input hidden): ").strip()
    if not client_secret:
        raise SystemExit("[ERROR] Client Secret cannot be empty.")

    payload = {
        "installed": {
            "client_id": client_id,
            "project_id": DEFAULT_PROJECT_ID,
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
            "auth_provider_x509_cert_url": "https://www.googleapis.com/oauth2/v1/certs",
            "client_secret": client_secret,
            "redirect_uris": ["http://localhost"],
        }
    }
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    os.chmod(target, 0o600)
    print(f"[OK] Saved {target} (chmod 600)")


if __name__ == "__main__":
    main()
