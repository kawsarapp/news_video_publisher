#!/usr/bin/env python3
"""One-time local OAuth 2.0 authorization helper for YouTube Data API v3.

Runs a temporary loopback HTTP server on 127.0.0.1, opens Google's OAuth consent
URL in your browser, exchanges the authorization code for an offline refresh token,
and writes the token JSON to `YOUTUBE_TOKEN_PATH` (inside gitignored `secrets/`).
"""

from __future__ import annotations

import base64
import hashlib
import http.server
import json
import os
import secrets
import urllib.parse
import webbrowser
from pathlib import Path
from typing import Any

import httpx

from publisher.config import get_settings

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
]


def _make_pkce_pair() -> tuple[str, str]:
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def main() -> None:
    settings = get_settings()
    secret_path = Path(
        os.environ.get("YOUTUBE_CLIENT_SECRET_PATH")
        or getattr(settings, "youtube_client_secret_path", "")
        or "./secrets/youtube_client_secret.json"
    )
    token_path = Path(
        os.environ.get("YOUTUBE_TOKEN_PATH")
        or getattr(settings, "youtube_token_path", "")
        or "./secrets/youtube_token.json"
    )

    if not secret_path.is_file():
        raise SystemExit(
            f"[ERROR] Client secret file not found: {secret_path}\n"
            "Move your downloaded Google OAuth client_secret_*.json to that path first."
        )

    raw = json.loads(secret_path.read_text(encoding="utf-8"))
    creds = raw.get("installed") or raw.get("web") or raw
    client_id = creds["client_id"]
    client_secret = creds["client_secret"]

    state = secrets.token_urlsafe(24)
    code_verifier, code_challenge = _make_pkce_pair()
    auth_result: dict[str, str] = {}

    class _CallbackHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            params = urllib.parse.parse_qs(parsed.query)
            if params.get("state", [""])[0] != state:
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Invalid OAuth state. Please retry.")
                return
            if "error" in params:
                auth_result["error"] = params["error"][0]
                self.send_response(400)
                self.end_headers()
                self.wfile.write(b"Authorization denied. You may close this tab.")
                return
            if "code" in params:
                auth_result["code"] = params["code"][0]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(
                    b"YouTube authorization succeeded! You may close this browser tab."
                )
                return
            self.send_response(404)
            self.end_headers()

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = http.server.HTTPServer(("127.0.0.1", 0), _CallbackHandler)
    port = server.server_address[1]
    redirect_uri = f"http://127.0.0.1:{port}/callback"

    query = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(SCOPES),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
        }
    )
    url = f"{AUTH_URL}?{query}"
    print("Opening browser for YouTube OAuth consent...")
    print(f"If the browser does not open automatically, visit:\n{url}\n")
    webbrowser.open(url)

    server.handle_request()
    server.server_close()

    if "error" in auth_result:
        raise SystemExit(f"[ERROR] OAuth failed: {auth_result['error']}")
    if "code" not in auth_result:
        raise SystemExit("[ERROR] No authorization code received.")

    resp = httpx.post(
        TOKEN_URL,
        data={
            "client_id": client_id,
            "client_secret": client_secret,
            "code": auth_result["code"],
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": redirect_uri,
        },
        timeout=30.0,
    )
    resp.raise_for_status()
    token_data = resp.json()

    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(json.dumps(token_data, indent=2), encoding="utf-8")
    os.chmod(token_path, 0o600)
    print(f"[OK] Saved YouTube OAuth token (chmod 600) to: {token_path}")


if __name__ == "__main__":
    main()
