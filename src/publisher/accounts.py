"""Multi-channel OAuth & credential store (YouTube Gmail OAuth + Facebook Pages)."""

from __future__ import annotations

import base64
import hashlib
import json
import os
import secrets
import urllib.parse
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


def extract_oauth_code_and_state(pasted: str) -> tuple[str, str, str]:
    """Extract (code, state, error) from a pasted OAuth callback URL, query string, or raw code.

    Supports:
    - Full URL: ``http://127.0.0.1:8787/api/oauth/google/callback?state=abc&code=4/0A...``
    - Query string: ``state=abc&code=4/0A...``
    - Raw Google authorization code: ``4/0A...``
    """
    raw = pasted.strip().strip('"').strip("'").strip()
    if not raw:
        return "", "", ""

    if "code=" in raw or "error=" in raw or "://" in raw:
        parsed = urllib.parse.urlparse(raw)
        qs = urllib.parse.parse_qs(parsed.query or (raw if "=" in raw and "://" not in raw else ""))
        code = (qs.get("code") or [""])[0].strip()
        state = (qs.get("state") or [""])[0].strip()
        err = (qs.get("error") or [""])[0].strip()
        return code, state, err

    # Fallback: user pasted the raw authorization code directly
    if len(raw) >= 12 and " " not in raw:
        return raw, "", ""
    return "", "", ""


def read_account_connection_mode(credentials_path: str | Path) -> str:
    """Read optional connection_mode metadata ('owner_direct', 'brand_manager', 'remote_owner')."""
    try:
        p = Path(credentials_path)
        if not p.is_file():
            return "owner_direct"
        data = json.loads(p.read_text(encoding="utf-8"))
        mode = str(data.get("connection_mode") or "").strip().lower()
        if mode in {"brand_manager", "remote_owner", "owner_direct"}:
            return mode
    except (OSError, ValueError, TypeError):
        pass
    return "owner_direct"


async def verify_youtube_token_and_channels(
    *,
    client_secret_path: Path,
    token_data: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]], str]:
    """Verify/refresh a YouTube OAuth token and inspect accessible channels & Brand Account status."""
    client_id, client_secret = load_google_client_creds(client_secret_path)
    updated_token = dict(token_data)
    access_token = str(updated_token.get("access_token") or "").strip()
    refresh_token = str(updated_token.get("refresh_token") or "").strip()

    async with httpx.AsyncClient(timeout=25.0) as client:
        if refresh_token:
            ref_resp = await client.post(
                GOOGLE_TOKEN_URL,
                data={
                    "client_id": client_id,
                    "client_secret": client_secret,
                    "refresh_token": refresh_token,
                    "grant_type": "refresh_token",
                },
            )
            if ref_resp.is_success:
                ref_json = ref_resp.json()
                access_token = str(ref_json.get("access_token") or access_token)
                updated_token["access_token"] = access_token
                if ref_json.get("expires_in"):
                    updated_token["expires_in"] = ref_json["expires_in"]
            elif not access_token:
                ref_resp.raise_for_status()

        if not access_token:
            raise ValueError("Token JSON must contain a valid refresh_token or access_token.")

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
            params={"part": "snippet,status,statistics", "mine": "true", "maxResults": 50},
            headers=headers,
        )
        ch_resp.raise_for_status()
        channels: list[dict[str, Any]] = []
        for item in ch_resp.json().get("items", []):
            snippet = item.get("snippet") or {}
            status = item.get("status") or {}
            stats = item.get("statistics") or {}
            channels.append(
                {
                    "id": str(item["id"]),
                    "title": str(snippet.get("title") or "YouTube Channel"),
                    "custom_url": str(snippet.get("customUrl") or ""),
                    "is_linked": bool(status.get("isLinked", True)),
                    "long_uploads_status": str(status.get("longUploadsStatus") or "unknown"),
                    "video_count": int(stats.get("videoCount") or 0),
                    "subscriber_count": int(stats.get("subscriberCount") or 0),
                }
            )

    return updated_token, channels, email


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
