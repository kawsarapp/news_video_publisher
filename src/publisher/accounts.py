"""Multi-channel OAuth & credential store (YouTube Gmail OAuth + Facebook Pages)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
from pathlib import Path
from typing import Any

import httpx

GOOGLE_AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
GOOGLE_TOKEN_URL = "https://oauth2.googleapis.com/token"
GOOGLE_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube",
    "https://www.googleapis.com/auth/userinfo.email",
]
FACEBOOK_GRAPH_URL = "https://graph.facebook.com/v21.0"


def make_pkce_pair() -> tuple[str, str]:
    """Generate a PKCE verifier and S256 challenge."""
    verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return verifier, challenge


def save_account_secret(secrets_dir: Path, account_id: str, payload: dict[str, Any]) -> Path:
    """Write per-account OAuth token JSON with chmod 600 inside gitignored secrets/accounts/."""
    acct_dir = secrets_dir / "accounts"
    acct_dir.mkdir(parents=True, exist_ok=True)
    target = acct_dir / f"{account_id}.json"
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(target, 0o600)
    return target


def load_google_client_creds(client_secret_path: Path) -> tuple[str, str]:
    """Read client_id and client_secret from Google OAuth JSON."""
    raw = json.loads(client_secret_path.read_text(encoding="utf-8"))
    creds = raw.get("installed") or raw.get("web") or raw
    return str(creds["client_id"]), str(creds["client_secret"])


async def exchange_google_code(
    *,
    client_secret_path: Path,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> tuple[dict[str, Any], list[dict[str, str]], str]:
    """Exchange Google OAuth code for permanent offline token + list of YouTube channels."""
    client_id, client_secret = load_google_client_creds(client_secret_path)
    async with httpx.AsyncClient(timeout=25.0) as client:
        tok_resp = await client.post(
            GOOGLE_TOKEN_URL,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "code_verifier": code_verifier,
                "grant_type": "authorization_code",
                "redirect_uri": redirect_uri,
            },
        )
        tok_resp.raise_for_status()
        token_data: dict[str, Any] = tok_resp.json()
        access_token = str(token_data["access_token"])
        headers = {"Authorization": f"Bearer {access_token}"}

        email = ""
        try:
            u_resp = await client.get(
                "https://www.googleapis.com/oauth2/v2/userinfo", headers=headers
            )
            if u_resp.is_success:
                email = str(u_resp.json().get("email") or "")
        except httpx.HTTPError:
            email = ""

        ch_resp = await client.get(
            "https://www.googleapis.com/youtube/v3/channels",
            params={"part": "snippet", "mine": "true", "maxResults": 50},
            headers=headers,
        )
        ch_resp.raise_for_status()
        channels = [
            {
                "id": str(item["id"]),
                "title": str(item["snippet"]["title"]),
            }
            for item in ch_resp.json().get("items", [])
        ]

    return token_data, channels, email


async def discover_facebook_pages(user_access_token: str) -> list[dict[str, str]]:
    """Fetch all Facebook Pages managed by a user access token (with Page Access Tokens)."""
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.get(
            f"{FACEBOOK_GRAPH_URL}/me/accounts",
            params={
                "fields": "id,name,access_token",
                "access_token": user_access_token.strip(),
            },
        )
        resp.raise_for_status()
        data = resp.json().get("data", [])
    return [
        {
            "id": str(item["id"]),
            "name": str(item["name"]),
            "access_token": str(item["access_token"]),
        }
        for item in data
        if item.get("id") and item.get("access_token")
    ]
