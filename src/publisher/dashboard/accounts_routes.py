"""Multi-channel OAuth & account management routes (Gmail/YouTube + Facebook Pages)."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import urllib.parse
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.exc import SQLAlchemyError

from publisher.accounts import (
    GOOGLE_AUTH_URL,
    GOOGLE_SCOPES,
    discover_facebook_pages,
    exchange_google_code,
    load_google_client_creds,
    make_pkce_pair,
    save_account_secret,
)
from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, ConnectedAccount, Platform
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.network_share import (
    connect_network_share,
    is_network_share_path,
    probe_folder_access,
)
from publisher.win_compat import is_different_windows_drive

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SECRETS_DIR = PROJECT_ROOT / "secrets"

# In-memory PKCE state store for active localhost OAuth handshakes
_PENDING_OAUTH: dict[str, dict[str, str]] = {}


class FacebookConnectRequest(BaseModel):
    page_name: str = Field(min_length=1, max_length=255)
    page_id: str = Field(min_length=3, max_length=128)
    page_access_token: str = Field(min_length=10)


class FacebookDiscoverRequest(BaseModel):
    user_access_token: str = Field(min_length=10)


class AccountUpdateRequest(BaseModel):
    is_active: bool | None = None
    privacy_status: Literal["private", "unlisted", "public"] | None = None
    route_tag: str | None = Field(default=None, max_length=64)


class ExportFolderConfigRequest(BaseModel):
    inbox_dir: str | None = Field(default=None, max_length=500)
    create_subfolders: bool = True
    ingest_mode: Literal["move", "copy", "direct"] | None = None
    auto_delete_local_copy: bool | None = None


class FolderTestRequest(BaseModel):
    path: str = Field(min_length=1, max_length=500)


class NetworkShareConnectRequest(BaseModel):
    share_path: str = Field(min_length=3, max_length=500)
    username: str = Field(default="", max_length=128)
    password: str = Field(default="", max_length=256)
    domain: str = Field(default="", max_length=128)


class GoogleClientCredsRequest(BaseModel):
    client_id: str = Field(min_length=10, max_length=255)
    client_secret: str = Field(min_length=8, max_length=255)
    client_type: Literal["installed", "web"] = "installed"


_SAFE_ROUTE_RE = re.compile(r"[^a-z0-9_-]+")
_INVISIBLE_PATH_CHARS = "\u200e\u200f\u202a\u202b\u202c\u202d\u202e\ufeff"
_WINDOWS_ILLEGAL_CHARS = re.compile(r'[<>"|?*]')
_WINDOWS_DRIVE_ONLY = re.compile(r"^[A-Za-z]:$")


def sanitize_route_tag(raw: str) -> str:
    """Normalize a user-provided folder/route tag into a safe lowercase folder name."""
    cleaned = _SAFE_ROUTE_RE.sub("_", raw.strip().lower()).strip("_-")
    return cleaned[:48] or "all"


def normalize_user_folder_path(raw: str) -> str:
    """Clean Windows Explorer 'Copy as path' quotes, invisible marks, and drive roots."""
    cleaned = raw.strip().strip(_INVISIBLE_PATH_CHARS).strip()
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in {'"', "'"}:
        cleaned = cleaned[1:-1].strip().strip(_INVISIBLE_PATH_CHARS).strip()
    if not cleaned:
        raise ValueError("Folder path cannot be empty.")
    if "\x00" in cleaned or "\r" in cleaned or "\n" in cleaned:
        raise ValueError("Folder path contains invalid control characters.")

    # Normalize bare Windows drive root like "D:" -> "D:\\"
    if _WINDOWS_DRIVE_ONLY.match(cleaned):
        cleaned = f"{cleaned}\\"

    # Allow POSIX mounted paths (including Linux GVFS /run/user/.../gvfs/smb-share:server=...)
    # and Windows UNC shares (\\192.168.1.50\Exports)
    if cleaned.startswith("/") and not cleaned.startswith("//"):
        if _WINDOWS_ILLEGAL_CHARS.search(cleaned):
            raise ValueError(f"Folder path contains invalid characters: {cleaned}")
        return cleaned

    # Reject illegal Windows path characters (allow drive colon at index 1, e.g. D:\Exports)
    check_part = cleaned[2:] if len(cleaned) >= 2 and cleaned[0].isalpha() and cleaned[1] == ":" else cleaned
    if _WINDOWS_ILLEGAL_CHARS.search(check_part) or ":" in check_part:
        raise ValueError(f"Folder path contains invalid characters: {cleaned}")
    return cleaned


def _format_env_value(value: str) -> str:
    safe_val = value.replace("\r", "").replace("\n", "").strip()
    # Single-quote if value has inline-comment pattern (" #") so python-dotenv keeps it intact
    if " #" in safe_val and "'" not in safe_val:
        return f"'{safe_val}'"
    return safe_val


def _upsert_env_key(env_path: Path, key: str, value: str) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    safe_val = _format_env_value(value)
    content = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
    line = f"{key}={safe_val}"
    if pattern.search(content):
        # Use lambda replacement so Windows backslashes (\N, \U, \t, \1) are NEVER treated as regex escapes
        content = pattern.sub(lambda _m: line, content, count=1)
    else:
        content = (content.rstrip() + "\n" if content.strip() else "") + f"{line}\n"
    env_path.write_text(content, encoding="utf-8")


def _resolve_google_secret_path(settings: Settings) -> Path:
    if settings.youtube_client_secret_path:
        p = Path(settings.youtube_client_secret_path)
        return p if p.is_absolute() else (PROJECT_ROOT / p)
    return SECRETS_DIR / "youtube_client_secret.json"


def _inspect_google_secret(secret_path: Path) -> tuple[bool, str, str]:
    """Return (configured, client_type, masked_client_id) for Google OAuth secret JSON."""
    if not secret_path.is_file():
        return False, "", ""
    try:
        raw = json.loads(secret_path.read_text(encoding="utf-8"))
        if "installed" in raw and isinstance(raw["installed"], dict):
            ctype = "installed"
            creds = raw["installed"]
        elif "web" in raw and isinstance(raw["web"], dict):
            ctype = "web"
            creds = raw["web"]
        else:
            ctype = "installed"
            creds = raw
        cid = str(creds.get("client_id") or "").strip()
        csec = str(creds.get("client_secret") or "").strip()
        if not cid or not csec:
            return False, "", ""
        preview = f"{cid[:10]}••••{cid[-18:]}" if len(cid) > 30 else cid
        return True, ctype, preview
    except (OSError, ValueError, TypeError):
        return False, "", ""


def _compute_google_redirect_uri(request: Request, client_type: str) -> str:
    base = str(request.base_url).rstrip("/")
    # Google Desktop ("installed") OAuth prefers 127.0.0.1 loopback over localhost
    if client_type == "installed":
        base = base.replace("://localhost:", "://127.0.0.1:")
    return f"{base}/api/oauth/google/callback"


def _write_google_client_secret(raw_json: dict[str, Any]) -> Path:
    SECRETS_DIR.mkdir(parents=True, exist_ok=True)
    target = SECRETS_DIR / "youtube_client_secret.json"
    target.write_text(json.dumps(raw_json, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(target, 0o600)
    _upsert_env_key(PROJECT_ROOT / ".env", "YOUTUBE_CLIENT_SECRET_PATH", "./secrets/youtube_client_secret.json")
    return target


def build_accounts_router(settings_override: Settings | None = None) -> APIRouter:
    """Create FastAPI router for multi-channel YouTube & Facebook account management."""
    router = APIRouter()

    def _cfg() -> Settings:
        return settings_override or get_settings()

    @router.get("/api/accounts")
    async def list_accounts() -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                rows = (
                    await session.execute(
                        select(ConnectedAccount).order_by(desc(ConnectedAccount.created_at))
                    )
                ).scalars().all()
                items = [
                    {
                        "id": a.id,
                        "platform": a.platform.value,
                        "account_name": a.account_name,
                        "external_id": a.external_id,
                        "email": a.email or "",
                        "is_active": a.is_active,
                        "privacy_status": a.privacy_status,
                        "route_tag": a.route_tag or "all",
                        "has_token": Path(a.credentials_path).is_file(),
                        "created_at": a.created_at.isoformat(),
                    }
                    for a in rows
                ]
        except (OSError, SQLAlchemyError):
            return {"items": [], "db_ok": False}
        finally:
            await engine.dispose()
        return {"items": items, "db_ok": True}

    @router.get("/api/oauth/google/status")
    async def google_oauth_status(request: Request) -> dict[str, Any]:
        """Return dynamic Google OAuth readiness, redirect URI, and legacy CLI token presence."""
        settings = _cfg()
        secret_path = _resolve_google_secret_path(settings)
        configured, client_type, client_id_preview = _inspect_google_secret(secret_path)

        token_path = (
            Path(settings.youtube_token_path)
            if settings.youtube_token_path
            else (SECRETS_DIR / "youtube_token.json")
        )
        if not token_path.is_absolute():
            token_path = PROJECT_ROOT / token_path

        return {
            "configured": configured,
            "client_type": client_type,
            "client_id_preview": client_id_preview,
            "redirect_uri": _compute_google_redirect_uri(request, client_type or "installed"),
            "has_legacy_token": configured and token_path.is_file(),
        }

    @router.post("/api/oauth/google/upload-secret")
    async def google_oauth_upload_secret(
        file: Annotated[UploadFile, File(...)],
    ) -> dict[str, Any]:
        """Upload Google Cloud client_secret_*.json directly from the dashboard (1-click setup)."""
        raw_bytes = await file.read()
        if len(raw_bytes) > 256 * 1024:
            raise HTTPException(status_code=413, detail="Client secret JSON file is too large.")
        try:
            parsed = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON file. Upload Google client_secret_*.json.") from exc

        creds = parsed.get("installed") or parsed.get("web") or parsed
        if not isinstance(creds, dict) or not creds.get("client_id") or not creds.get("client_secret"):
            raise HTTPException(
                status_code=400,
                detail="JSON is missing client_id or client_secret. Download OAuth Client JSON from Google Cloud.",
            )

        target = _write_google_client_secret(parsed)
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="google_oauth_configured",
                        actor="dashboard",
                        message="Uploaded Google OAuth client_secret.json via dashboard",
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return {"ok": True, "path": str(target), "client_type": "web" if "web" in parsed else "installed"}

    @router.post("/api/oauth/google/save-creds")
    async def google_oauth_save_creds(body: GoogleClientCredsRequest) -> dict[str, Any]:
        """Save pasted Google OAuth Client ID + Client Secret directly from the dashboard."""
        payload = {
            body.client_type: {
                "client_id": body.client_id.strip(),
                "client_secret": body.client_secret.strip(),
                "auth_uri": GOOGLE_AUTH_URL,
                "token_uri": "https://oauth2.googleapis.com/token",
                "redirect_uris": ["http://127.0.0.1"],
            }
        }
        target = _write_google_client_secret(payload)
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="google_oauth_configured",
                        actor="dashboard",
                        message=f"Saved Google OAuth ({body.client_type}) credentials via dashboard",
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return {"ok": True, "path": str(target), "client_type": body.client_type}

    @router.get("/api/oauth/google/start")
    async def google_oauth_start(request: Request) -> RedirectResponse:
        """Start 1-click Sign in with Google OAuth (multi-channel, offline refresh token)."""
        settings = _cfg()
        secret_path = _resolve_google_secret_path(settings)
        configured, client_type, _ = _inspect_google_secret(secret_path)
        if not configured:
            return RedirectResponse(url="/?oauth_error=missing_secret#accounts", status_code=302)

        client_id, _ = load_google_client_creds(secret_path)
        state = secrets.token_urlsafe(24)
        verifier, challenge = make_pkce_pair()
        redirect_uri = _compute_google_redirect_uri(request, client_type)
        _PENDING_OAUTH[state] = {"verifier": verifier, "redirect_uri": redirect_uri}

        query = urllib.parse.urlencode(
            {
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "response_type": "code",
                "scope": " ".join(GOOGLE_SCOPES),
                "access_type": "offline",
                "prompt": "consent select_account",
                "state": state,
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            }
        )
        return RedirectResponse(url=f"{GOOGLE_AUTH_URL}?{query}", status_code=302)

    @router.get("/api/oauth/google/callback")
    async def google_oauth_callback(
        code: str = "",
        state: str = "",
        error: str = "",
        error_description: str = "",
    ) -> RedirectResponse:
        """Handle Google OAuth callback, persist offline refresh token & YouTube channels."""
        settings = _cfg()
        if error or not code or state not in _PENDING_OAUTH:
            reason = error or ("expired_session" if state not in _PENDING_OAUTH else "google_denied")
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    session.add(
                        AuditLog(
                            event_type="google_oauth_failed",
                            severity="ERROR",
                            actor="dashboard",
                            message=f"Google OAuth callback error: {reason} {error_description}".strip(),
                        )
                    )
            except (OSError, SQLAlchemyError):
                pass
            finally:
                await engine.dispose()
            return RedirectResponse(
                url=f"/?oauth_error={urllib.parse.quote(reason)}#accounts", status_code=302
            )

        pending = _PENDING_OAUTH.pop(state)
        secret_path = _resolve_google_secret_path(settings)
        try:
            token_data, channels, email = await exchange_google_code(
                client_secret_path=secret_path,
                code=code,
                code_verifier=pending["verifier"],
                redirect_uri=pending["redirect_uri"],
            )
        except (httpx.HTTPError, KeyError, ValueError) as exc:
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    session.add(
                        AuditLog(
                            event_type="google_oauth_failed",
                            severity="ERROR",
                            actor="dashboard",
                            message=f"Google OAuth token exchange failed: {exc}",
                        )
                    )
            except (OSError, SQLAlchemyError):
                pass
            finally:
                await engine.dispose()
            return RedirectResponse(url="/?oauth_error=exchange_failed#accounts", status_code=302)

        if not channels:
            channels = [{"id": email or f"yt-{secrets.token_hex(4)}", "title": email or "YouTube"}]

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                for ch in channels:
                    existing = (
                        await session.execute(
                            select(ConnectedAccount).where(
                                ConnectedAccount.platform == Platform.YOUTUBE,
                                ConnectedAccount.external_id == ch["id"],
                            )
                        )
                    ).scalar_one_or_none()

                    if existing is None:
                        acct = ConnectedAccount(
                            platform=Platform.YOUTUBE,
                            account_name=ch["title"],
                            external_id=ch["id"],
                            email=email or None,
                            is_active=True,
                            privacy_status=settings.youtube_privacy_status,
                            credentials_path="",
                        )
                        session.add(acct)
                        await session.flush()
                        cred_file = save_account_secret(SECRETS_DIR, acct.id, token_data)
                        acct.credentials_path = str(cred_file)
                    else:
                        existing.account_name = ch["title"]
                        if email:
                            existing.email = email
                        cred_file = save_account_secret(SECRETS_DIR, existing.id, token_data)
                        existing.credentials_path = str(cred_file)
                        existing.is_active = True

                    session.add(
                        AuditLog(
                            event_type="youtube_channel_connected",
                            actor="dashboard",
                            message=f"Connected YouTube channel {ch['title']} ({ch['id']})",
                        )
                    )
        finally:
            await engine.dispose()

        return RedirectResponse(url="/?oauth_ok=youtube#accounts", status_code=302)

    @router.post("/api/accounts/facebook/discover")
    async def facebook_discover(body: FacebookDiscoverRequest) -> dict[str, Any]:
        """Auto-discover all Facebook Pages from a User Access Token and save them."""
        try:
            pages = await discover_facebook_pages(body.user_access_token)
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=400, detail=f"Facebook Graph API error: {exc}"
            ) from exc

        if not pages:
            raise HTTPException(
                status_code=400,
                detail="No Facebook Pages found for this token. Ensure pages_manage_posts scope.",
            )

        settings = _cfg()
        saved_names: list[str] = []
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                for page in pages:
                    existing = (
                        await session.execute(
                            select(ConnectedAccount).where(
                                ConnectedAccount.platform == Platform.FACEBOOK,
                                ConnectedAccount.external_id == page["id"],
                            )
                        )
                    ).scalar_one_or_none()

                    payload = {"page_id": page["id"], "page_access_token": page["access_token"]}
                    if existing is None:
                        acct = ConnectedAccount(
                            platform=Platform.FACEBOOK,
                            account_name=page["name"],
                            external_id=page["id"],
                            is_active=True,
                            privacy_status="public",
                            credentials_path="",
                        )
                        session.add(acct)
                        await session.flush()
                        acct.credentials_path = str(save_account_secret(SECRETS_DIR, acct.id, payload))
                    else:
                        existing.account_name = page["name"]
                        existing.credentials_path = str(
                            save_account_secret(SECRETS_DIR, existing.id, payload)
                        )
                        existing.is_active = True
                    saved_names.append(page["name"])
                    session.add(
                        AuditLog(
                            event_type="facebook_page_connected",
                            actor="dashboard",
                            message=f"Connected Facebook Page {page['name']} ({page['id']})",
                        )
                    )
        finally:
            await engine.dispose()
        return {"ok": True, "connected_pages": saved_names}

    @router.post("/api/accounts/facebook/connect")
    async def facebook_connect_single(body: FacebookConnectRequest) -> dict[str, Any]:
        """Save a single Facebook Page directly with its Page ID and Page Access Token."""
        settings = _cfg()
        payload = {
            "page_id": body.page_id.strip(),
            "page_access_token": body.page_access_token.strip(),
        }
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                existing = (
                    await session.execute(
                        select(ConnectedAccount).where(
                            ConnectedAccount.platform == Platform.FACEBOOK,
                            ConnectedAccount.external_id == body.page_id.strip(),
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    acct = ConnectedAccount(
                        platform=Platform.FACEBOOK,
                        account_name=body.page_name.strip(),
                        external_id=body.page_id.strip(),
                        is_active=True,
                        privacy_status="public",
                        credentials_path="",
                    )
                    session.add(acct)
                    await session.flush()
                    acct.credentials_path = str(save_account_secret(SECRETS_DIR, acct.id, payload))
                else:
                    existing.account_name = body.page_name.strip()
                    existing.credentials_path = str(
                        save_account_secret(SECRETS_DIR, existing.id, payload)
                    )
                    existing.is_active = True
                session.add(
                    AuditLog(
                        event_type="facebook_page_connected",
                        actor="dashboard",
                        message=f"Connected Facebook Page {body.page_name.strip()}",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "page_name": body.page_name.strip()}

    @router.patch("/api/accounts/{account_id}")
    async def update_account(account_id: str, body: AccountUpdateRequest) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                acct = (
                    await session.execute(
                        select(ConnectedAccount).where(ConnectedAccount.id == account_id)
                    )
                ).scalar_one_or_none()
                if acct is None:
                    raise HTTPException(status_code=404, detail="Account not found")
                if body.is_active is not None:
                    acct.is_active = body.is_active
                if body.privacy_status is not None:
                    acct.privacy_status = body.privacy_status
                if body.route_tag is not None:
                    acct.route_tag = sanitize_route_tag(body.route_tag)
                session.add(
                    AuditLog(
                        event_type="account_updated",
                        actor="dashboard",
                        message=(
                            f"Updated {acct.account_name}: active={acct.is_active}, "
                            f"privacy={acct.privacy_status}, route={acct.route_tag}"
                        ),
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "id": account_id}

    @router.get("/api/export-folders")
    async def list_export_folders() -> dict[str, Any]:
        """Return the active Export Root Folder and every channel/page route subfolder."""
        settings = _cfg()
        root = settings.inbox_dir
        if not root.is_absolute():
            root = (PROJECT_ROOT / root).resolve()

        accounts: list[ConnectedAccount] = []
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                accounts = list(
                    (
                        await session.execute(
                            select(ConnectedAccount).order_by(ConnectedAccount.account_name)
                        )
                    ).scalars().all()
                )
        except (OSError, SQLAlchemyError):
            accounts = []
        finally:
            await engine.dispose()

        route_map: dict[str, list[str]] = {"all": [], "breaking": []}
        for acct in accounts:
            if not acct.is_active:
                continue
            tag = sanitize_route_tag(acct.route_tag or "all")
            label = f"{acct.platform.value.upper()}: {acct.account_name}"
            route_map.setdefault(tag, []).append(label)
            if tag == "all":
                route_map["breaking"].append(label)

        folders: list[dict[str, Any]] = []
        for tag, targets in route_map.items():
            folder_path = root if tag == "all" else (root / tag)
            try:
                folder_exists = folder_path.is_dir()
            except OSError:
                folder_exists = False
            folders.append(
                {
                    "route_tag": tag,
                    "path": str(folder_path),
                    "exists": folder_exists,
                    "priority": "BREAKING (Instant)" if tag == "breaking" else "Normal",
                    "targets": targets or (["All active channels"] if tag in {"all", "breaking"} else []),
                }
            )

        return {
            "inbox_dir_configured": str(settings.inbox_dir),
            "inbox_dir_resolved": str(root),
            "ingest_mode": settings.inbox_ingest_mode,
            "auto_delete_local_copy": settings.auto_delete_local_copy_after_upload,
            "is_network_share": is_network_share_path(root),
            "folders": folders,
        }

    @router.post("/api/export-folders/test")
    async def api_test_export_folder(body: FolderTestRequest) -> dict[str, Any]:
        """Test read/write accessibility of any local folder or Office LAN / SMB share."""
        try:
            cleaned = normalize_user_folder_path(body.path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        target = Path(cleaned)
        if not target.is_absolute():
            target = (PROJECT_ROOT / target).resolve()
        report = await asyncio.to_thread(probe_folder_access, target)
        return {"ok": report["readable"], **report}

    @router.post("/api/export-folders/connect-share")
    async def api_connect_network_share(body: NetworkShareConnectRequest) -> dict[str, Any]:
        """Connect an Office LAN / SMB share on Windows (UNC + cmdkey) or Linux (GVFS/CIFS)."""
        settings = _cfg()
        try:
            result = await asyncio.to_thread(
                connect_network_share,
                body.share_path,
                username=body.username,
                password=body.password,
                domain=body.domain,
            )
        except (OSError, RuntimeError, ValueError) as exc:
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    session.add(
                        AuditLog(
                            event_type="network_share_connect_failed",
                            severity="ERROR",
                            actor="dashboard",
                            message=f"Network share connect failed for '{body.share_path}': {exc}",
                        )
                    )
            except (OSError, SQLAlchemyError):
                pass
            finally:
                await engine.dispose()
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="network_share_connected",
                        actor="dashboard",
                        message=f"Connected LAN share ({result['os']}): {result['resolved_path']}",
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return result

    @router.post("/api/export-folders/configure")
    async def configure_export_folders(body: ExportFolderConfigRequest) -> dict[str, Any]:
        """Set custom Editor Export Folder or Office LAN Share and configure ingest mode."""
        settings = _cfg()
        is_net = False
        read_only_share = False
        chosen_mode = body.ingest_mode
        try:
            if body.inbox_dir and body.inbox_dir.strip():
                cleaned_path = normalize_user_folder_path(body.inbox_dir)
                new_path = Path(cleaned_path)
                if not new_path.is_absolute():
                    new_path = (PROJECT_ROOT / new_path).resolve()
                is_net = is_network_share_path(new_path)
                # Never call mkdir() on an already-existing folder/network share root (avoids WinError 5)
                if not new_path.is_dir():
                    new_path.mkdir(parents=True, exist_ok=True)
                _upsert_env_key(PROJECT_ROOT / ".env", "INBOX_DIR", str(new_path))
                if "INBOX_DIR" in os.environ:
                    os.environ["INBOX_DIR"] = str(new_path)
                # On Windows LOCAL different drive (e.g. D:\ vs C:\), colocate .nvp_processing
                # on that local drive for instant 0.01s moves — NEVER put processing on a LAN share!
                if is_net:
                    _upsert_env_key(PROJECT_ROOT / ".env", "PROCESSING_DIR", "./data/processing")
                    if "PROCESSING_DIR" in os.environ:
                        os.environ["PROCESSING_DIR"] = "./data/processing"
                    if chosen_mode is None:
                        chosen_mode = "copy"
                elif is_different_windows_drive(new_path, PROJECT_ROOT):
                    fast_proc = new_path / ".nvp_processing"
                    if not fast_proc.is_dir():
                        fast_proc.mkdir(parents=True, exist_ok=True)
                    _upsert_env_key(PROJECT_ROOT / ".env", "PROCESSING_DIR", str(fast_proc))
                    if "PROCESSING_DIR" in os.environ:
                        os.environ["PROCESSING_DIR"] = str(fast_proc)
                root = new_path
            else:
                root = settings.inbox_dir
                if not root.is_absolute():
                    root = (PROJECT_ROOT / root).resolve()
                is_net = is_network_share_path(root)
                if not root.is_dir():
                    root.mkdir(parents=True, exist_ok=True)

            if chosen_mode is not None:
                _upsert_env_key(PROJECT_ROOT / ".env", "INBOX_INGEST_MODE", chosen_mode)
                if "INBOX_INGEST_MODE" in os.environ:
                    os.environ["INBOX_INGEST_MODE"] = chosen_mode

            if body.auto_delete_local_copy is not None:
                val_str = "true" if body.auto_delete_local_copy else "false"
                _upsert_env_key(
                    PROJECT_ROOT / ".env", "AUTO_DELETE_LOCAL_COPY_AFTER_UPLOAD", val_str
                )
        except (OSError, ValueError) as exc:
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    session.add(
                        AuditLog(
                            event_type="export_folder_error",
                            severity="ERROR",
                            actor="dashboard",
                            message=f"Failed to configure export folder '{body.inbox_dir}': {exc}",
                        )
                    )
            except (OSError, SQLAlchemyError):
                pass
            finally:
                await engine.dispose()
            raise HTTPException(
                status_code=400,
                detail=f"Cannot access or create export folder: {exc}",
            ) from exc

        created: list[str] = []
        if body.create_subfolders:
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    accounts = (await session.execute(select(ConnectedAccount))).scalars().all()
                    tags = {"breaking"} | {
                        sanitize_route_tag(a.route_tag or "all")
                        for a in accounts
                        if (a.route_tag or "all") != "all"
                    }
                    for tag in sorted(tags):
                        sub = root / tag
                        try:
                            if not sub.is_dir():
                                sub.mkdir(parents=True, exist_ok=True)
                            created.append(str(sub))
                        except OSError:
                            if is_net:
                                read_only_share = True
                            else:
                                raise
                    session.add(
                        AuditLog(
                            event_type="export_folders_configured",
                            actor="dashboard",
                            message=(
                                f"Configured export root {root} "
                                f"(mode={chosen_mode or settings.inbox_ingest_mode}, "
                                f"subfolders={len(created)}, read_only={read_only_share})"
                            ),
                        )
                    )
            except (OSError, SQLAlchemyError):
                try:
                    sub = root / "breaking"
                    if not sub.is_dir():
                        sub.mkdir(parents=True, exist_ok=True)
                    created.append(str(sub))
                except OSError as exc:
                    if is_net:
                        read_only_share = True
                    else:
                        raise HTTPException(
                            status_code=400,
                            detail=f"Export folder saved, but subfolder creation failed: {exc}",
                        ) from exc
            finally:
                await engine.dispose()

        return {
            "ok": True,
            "inbox_dir": str(root),
            "ingest_mode": chosen_mode or settings.inbox_ingest_mode,
            "is_network_share": is_net,
            "read_only_share": read_only_share,
            "created_subfolders": created,
        }

    @router.delete("/api/accounts/{account_id}")
    async def delete_account(account_id: str) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                acct = (
                    await session.execute(
                        select(ConnectedAccount).where(ConnectedAccount.id == account_id)
                    )
                ).scalar_one_or_none()
                if acct is None:
                    raise HTTPException(status_code=404, detail="Account not found")
                cred_path = Path(acct.credentials_path)
                name = acct.account_name
                await session.delete(acct)
                session.add(
                    AuditLog(
                        event_type="account_disconnected",
                        severity="WARNING",
                        actor="dashboard",
                        message=f"Disconnected {name} ({account_id})",
                    )
                )
            if cred_path.is_file() and cred_path.resolve().is_relative_to((SECRETS_DIR / "accounts").resolve()):
                cred_path.unlink(missing_ok=True)
        finally:
            await engine.dispose()
        return {"ok": True, "deleted": account_id}

    @router.post("/api/accounts/import-existing-youtube")
    async def import_existing_youtube() -> dict[str, Any]:
        """Import the already-authorized secrets/youtube_token.json into ConnectedAccount."""
        settings = _cfg()
        secret_p = Path(settings.youtube_client_secret_path or "")
        token_p = Path(settings.youtube_token_path or "")
        if not (secret_p.is_file() and token_p.is_file()):
            raise HTTPException(status_code=400, detail="No existing youtube_token.json found.")

        from publisher.uploaders.youtube import YouTubeUploader

        uploader = YouTubeUploader(client_secret_path=secret_p, token_path=token_p)
        async with httpx.AsyncClient(timeout=20.0) as client:
            access_token = await uploader._get_access_token(client)
            ch_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {access_token}"},
            )
            ch_resp.raise_for_status()
            items = ch_resp.json().get("items", [])

        if not items:
            raise HTTPException(status_code=404, detail="No YouTube channel found on token.")

        ch = items[0]
        token_data = json.loads(token_p.read_text(encoding="utf-8"))
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                existing = (
                    await session.execute(
                        select(ConnectedAccount).where(
                            ConnectedAccount.platform == Platform.YOUTUBE,
                            ConnectedAccount.external_id == ch["id"],
                        )
                    )
                ).scalar_one_or_none()
                if existing is None:
                    acct = ConnectedAccount(
                        platform=Platform.YOUTUBE,
                        account_name=ch["snippet"]["title"],
                        external_id=ch["id"],
                        is_active=True,
                        privacy_status=settings.youtube_privacy_status,
                        credentials_path="",
                    )
                    session.add(acct)
                    await session.flush()
                    acct.credentials_path = str(save_account_secret(SECRETS_DIR, acct.id, token_data))
        finally:
            await engine.dispose()
        return {"ok": True, "channel": ch["snippet"]["title"]}

    return router
