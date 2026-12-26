"""Enterprise v1.4.0 Dashboard Routes: Quota Pool, Playlists, Takedown, Updater, Cluster, Reports, 2FA."""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, Literal

import httpx
from fastapi import APIRouter, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field
from sqlalchemy import desc, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from publisher.cluster import (
    build_helper_join_config,
    get_local_lan_ip,
    list_cluster_workers,
)
from publisher.config import Settings, get_settings
from publisher.dashboard.accounts_routes import _upsert_env_key
from publisher.dashboard.reports import (
    build_daily_telegram_report,
    build_editor_report_csv,
    compute_editor_performance,
)
from publisher.db.models import (
    AdminTwoFactorConfig,
    AuditLog,
    ConnectedAccount,
    JobStatus,
    Platform,
    VideoJob,
    YouTubeQuotaProject,
)
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.maintenance import (
    compute_local_storage_usage,
    enforce_local_storage_budget,
)
from publisher.notifications.telegram import send_telegram_alert
from publisher.security.totp import (
    build_otpauth_uri,
    generate_telegram_otp,
    generate_totp_secret,
    hash_otp,
    verify_otp_hash,
    verify_totp,
)
from publisher.updater import apply_git_update, check_for_updates
from publisher.uploaders.takedown import TakedownMode, execute_job_takedown
from publisher.uploaders.youtube import YouTubeUploader
from publisher.uploaders.youtube_playlists import ensure_channel_playlists
from publisher.uploaders.youtube_pool import save_pool_secret_file, today_utc_str
from publisher.win_compat import run_subprocess_safe

PROJECT_ROOT = Path(__file__).resolve().parents[3]
SECRETS_DIR = PROJECT_ROOT / "secrets"


class TakedownRequest(BaseModel):
    mode: TakedownMode = "private"
    otp_code: str = Field(default="", max_length=16)


class AutoStartRequest(BaseModel):
    enable: bool = True


class ClusterJoinRequest(BaseModel):
    master_ip: str = Field(min_length=3, max_length=128)
    pg_port: int = Field(default=54332, ge=1, le=65535)
    redis_port: int = Field(default=6379, ge=1, le=65535)
    db_password: str = Field(default="db", max_length=128)
    redis_password: str = Field(default="", max_length=128)
    shared_inbox_dir: str = Field(default="", max_length=500)
    worker_name: str = Field(default="", max_length=64)


class TwoFactorSetupRequest(BaseModel):
    method: Literal["totp", "telegram", "off"]
    otp_code: str = Field(default="", max_length=16)


class StoragePolicyRequest(BaseModel):
    enable_local_auto_delete: bool = True
    max_local_storage_gb: float = Field(default=100.0, ge=1.0, le=5000.0)
    local_retention_hours: float = Field(default=24.0, ge=0.0, le=720.0)


class TwoFactorVerifyRequest(BaseModel):
    code: str = Field(min_length=6, max_length=12)


async def verify_admin_2fa_if_enabled(session: Any, otp_code: str) -> None:
    """Enforce Admin 2FA verification on sensitive actions whenever 2FA is enabled."""
    cfg = (
        await session.execute(select(AdminTwoFactorConfig).where(AdminTwoFactorConfig.id == 1))
    ).scalar_one_or_none()
    if cfg is None or not cfg.is_enabled or cfg.method == "off":
        return

    code = otp_code.strip()
    if not code:
        raise HTTPException(
            status_code=403,
            detail="Admin 2FA is enabled — enter your 6-digit verification code.",
        )

    ok = False
    if cfg.method == "totp" and cfg.totp_secret:
        ok = verify_totp(cfg.totp_secret, code)
    elif (
        cfg.method == "telegram"
        and cfg.otp_hash
        and cfg.otp_expires_at
        and cfg.otp_expires_at >= datetime.now(UTC)
        and verify_otp_hash(code, cfg.otp_hash)
    ):
        ok = True
        cfg.otp_hash = None
        cfg.otp_expires_at = None

    if not ok:
        session.add(
            AuditLog(
                event_type="admin_2fa_failed",
                severity="WARNING",
                actor="dashboard",
                message=f"Rejected invalid 2FA code (method={cfg.method})",
            )
        )
        raise HTTPException(status_code=403, detail="Invalid or expired 2FA code.")


def build_enterprise_router(settings_override: Settings | None = None) -> APIRouter:
    """Create FastAPI router for v1.4.0 Enterprise features."""
    router = APIRouter()

    def _cfg() -> Settings:
        return settings_override or get_settings()

    # -------------------- #1 YOUTUBE QUOTA AUTO-POOL --------------------
    @router.get("/api/youtube-pool")
    async def list_youtube_pool() -> dict[str, Any]:
        settings = _cfg()
        day = today_utc_str()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                rows = (
                    await session.execute(
                        select(YouTubeQuotaProject).order_by(desc(YouTubeQuotaProject.created_at))
                    )
                ).scalars().all()
                items = [
                    {
                        "id": p.id,
                        "name": p.name,
                        "daily_limit_units": p.daily_limit_units,
                        "used_units_today": p.used_units_today if p.quota_date == day else 0,
                        "remaining_units": max(
                            0,
                            p.daily_limit_units - (p.used_units_today if p.quota_date == day else 0),
                        ),
                        "is_active": p.is_active,
                        "has_file": Path(p.secret_path).is_file(),
                        "last_error": p.last_error or "",
                    }
                    for p in rows
                ]
        except (OSError, SQLAlchemyError):
            return {"items": [], "total_daily_capacity": 0}
        finally:
            await engine.dispose()
        total_cap = sum(i["daily_limit_units"] for i in items if i["is_active"])
        return {"items": items, "total_daily_capacity": total_cap}

    @router.post("/api/youtube-pool/add")
    async def add_youtube_pool_project(
        name: Annotated[str, Form(...)],
        daily_limit_units: Annotated[int, Form()] = 10000,
        file: Annotated[UploadFile, File(...)] = ...,
    ) -> dict[str, Any]:
        raw = await file.read()
        if len(raw) > 256 * 1024:
            raise HTTPException(status_code=413, detail="JSON file too large.")
        try:
            parsed = json.loads(raw.decode("utf-8"))
            saved_path = save_pool_secret_file(SECRETS_DIR, name, parsed)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                existing = (
                    await session.execute(
                        select(YouTubeQuotaProject).where(YouTubeQuotaProject.name == name.strip())
                    )
                ).scalar_one_or_none()
                if existing is None:
                    proj = YouTubeQuotaProject(
                        name=name.strip(),
                        secret_path=str(saved_path),
                        daily_limit_units=max(1600, daily_limit_units),
                        used_units_today=0,
                        quota_date=today_utc_str(),
                        is_active=True,
                    )
                    session.add(proj)
                else:
                    existing.secret_path = str(saved_path)
                    existing.daily_limit_units = max(1600, daily_limit_units)
                    existing.is_active = True
                    existing.last_error = None
                session.add(
                    AuditLog(
                        event_type="youtube_quota_pool_added",
                        actor="dashboard",
                        message=f"Added YouTube OAuth quota project '{name.strip()}' ({daily_limit_units} units/day)",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "name": name.strip(), "daily_limit_units": daily_limit_units}

    @router.delete("/api/youtube-pool/{project_id}")
    async def delete_youtube_pool_project(project_id: str) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                proj = (
                    await session.execute(
                        select(YouTubeQuotaProject).where(YouTubeQuotaProject.id == project_id)
                    )
                ).scalar_one_or_none()
                if proj is None:
                    raise HTTPException(status_code=404, detail="Quota project not found")
                pfile = Path(proj.secret_path)
                pname = proj.name
                await session.delete(proj)
                session.add(
                    AuditLog(
                        event_type="youtube_quota_pool_removed",
                        severity="WARNING",
                        actor="dashboard",
                        message=f"Removed YouTube OAuth quota project '{pname}'",
                    )
                )
            if pfile.is_file() and pfile.resolve().is_relative_to((SECRETS_DIR / "youtube_pool").resolve()):
                pfile.unlink(missing_ok=True)
        finally:
            await engine.dispose()
        return {"ok": True, "deleted": project_id}

    # -------------------- #4 AUTO-CREATE MISSING YOUTUBE PLAYLISTS --------------------
    @router.post("/api/accounts/{account_id}/sync-playlists")
    async def sync_channel_playlists(account_id: str) -> dict[str, Any]:
        """Auto-fetch & create missing category playlists on a connected YouTube channel."""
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
                if acct is None or acct.platform != Platform.YOUTUBE:
                    raise HTTPException(status_code=404, detail="YouTube account not found")
                secret_path = Path(
                    settings.youtube_client_secret_path
                    or str(SECRETS_DIR / "youtube_client_secret.json")
                )
                token_path = Path(acct.credentials_path)
                if not (secret_path.is_file() and token_path.is_file()):
                    raise HTTPException(status_code=400, detail="Missing YouTube OAuth secret or token file.")

                helper = YouTubeUploader(client_secret_path=secret_path, token_path=token_path)
                try:
                    access_token = await helper.get_access_token()
                    updated_map, created_titles = await ensure_channel_playlists(
                        access_token,
                        existing_map=acct.playlist_map or {},
                        create_missing=True,
                    )
                except httpx.HTTPError as exc:
                    raise HTTPException(status_code=400, detail=f"YouTube Playlist API error: {exc}") from exc

                acct.playlist_map = updated_map
                session.add(
                    AuditLog(
                        event_type="youtube_playlists_synced",
                        actor="dashboard",
                        message=(
                            f"Synced playlists for {acct.account_name}: "
                            f"{len(updated_map)} mapped, {len(created_titles)} newly created"
                        ),
                    )
                )
        finally:
            await engine.dispose()
        return {
            "ok": True,
            "mapped_count": len(updated_map),
            "created": created_titles,
            "playlist_map": updated_map,
        }

    # -------------------- #3 EMERGENCY UNLIST / TAKEDOWN --------------------
    @router.post("/api/jobs/{job_id}/takedown")
    async def emergency_takedown_job(job_id: str, body: TakedownRequest) -> dict[str, Any]:
        """1-Click Emergency Unlist / Private / Delete across YouTube & Facebook."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                await verify_admin_2fa_if_enabled(session, body.otp_code)
                job = (
                    await session.execute(
                        select(VideoJob)
                        .options(selectinload(VideoJob.uploads))
                        .where(VideoJob.id == job_id)
                    )
                ).scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                accounts = list((await session.execute(select(ConnectedAccount))).scalars().all())
                results = await execute_job_takedown(
                    uploads=list(job.uploads),
                    accounts=accounts,
                    settings=settings,
                    mode=body.mode,
                )
                job.status = JobStatus.PAUSED
                job.error_message = f"Emergency takedown ({body.mode}) executed from dashboard"
                session.add(
                    AuditLog(
                        event_type="emergency_takedown",
                        severity="WARNING",
                        job_id=job.id,
                        actor="dashboard",
                        message=f"Emergency takedown ({body.mode}) for {job.bundle_name}",
                        details={"results": results},
                    )
                )
        finally:
            await engine.dispose()

        if settings.telegram_bot_token and settings.telegram_admin_chat_id:
            await send_telegram_alert(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_admin_chat_id,
                message=f"🚨 [EMERGENCY TAKEDOWN: {body.mode.upper()}] Job {job_id}\nResults: {len(results)} platform(s) processed.",
            )
        return {"ok": True, "job_id": job_id, "mode": body.mode, "results": results}

    # -------------------- #5 WINDOWS / LINUX AUTO-START --------------------
    @router.post("/api/system/autostart")
    async def configure_boot_autostart(body: AutoStartRequest) -> dict[str, Any]:
        """Enable or disable 24/7 OS Boot Auto-Start on Windows (Task Scheduler) or Linux (systemd)."""
        if sys.platform == "win32":
            script = PROJECT_ROOT / "scripts" / "windows_autostart.ps1"
            cmd = ["powershell.exe", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(script)]
            if not body.enable:
                cmd.append("-Remove")
            proc = await asyncio.to_thread(run_subprocess_safe, cmd, timeout=30)
            if proc.returncode != 0:
                raise HTTPException(
                    status_code=500, detail=(proc.stderr or proc.stdout).strip()[:240]
                )
            return {"ok": True, "os": "Windows", "enabled": body.enable, "detail": proc.stdout.strip()}

        script = PROJECT_ROOT / "scripts" / "enable_linux_autostart.sh"
        if not body.enable:
            return {
                "ok": True,
                "os": "Linux",
                "enabled": False,
                "detail": "Run: systemctl --user disable nvp-watcher nvp-worker nvp-dashboard",
            }
        proc = await asyncio.to_thread(run_subprocess_safe, ["bash", str(script)], timeout=30)
        return {
            "ok": proc.returncode == 0,
            "os": "Linux",
            "enabled": proc.returncode == 0,
            "detail": (proc.stdout or proc.stderr).strip()[:240],
        }

    # -------------------- #6 AUTO-UPDATE CHECKER --------------------
    @router.get("/api/system/check-update")
    async def api_check_update(force: bool = Query(default=False)) -> dict[str, Any]:
        return await check_for_updates(force=force)

    @router.post("/api/system/apply-update")
    async def api_apply_update() -> dict[str, Any]:
        res = await asyncio.to_thread(apply_git_update, PROJECT_ROOT)
        if not res["ok"]:
            raise HTTPException(status_code=400, detail=res["message"])
        return res

    # -------------------- #7 MULTI-PC DISTRIBUTED CLUSTER --------------------
    @router.get("/api/cluster/status")
    async def api_cluster_status() -> dict[str, Any]:
        settings = _cfg()
        workers = await list_cluster_workers(settings.redis_url)
        return {
            "role": settings.cluster_role,
            "lan_ip": get_local_lan_ip(),
            "pg_port": 54332,
            "redis_port": 6379,
            "workers": workers,
        }

    @router.post("/api/cluster/join")
    async def api_cluster_join(body: ClusterJoinRequest) -> dict[str, Any]:
        try:
            updates = build_helper_join_config(
                master_ip=body.master_ip,
                pg_port=body.pg_port,
                redis_port=body.redis_port,
                db_password=body.db_password,
                redis_password=body.redis_password,
                shared_inbox_dir=body.shared_inbox_dir,
                worker_name=body.worker_name,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        env_path = PROJECT_ROOT / ".env"
        for k, v in updates.items():
            _upsert_env_key(env_path, k, v)
        return {
            "ok": True,
            "role": "worker",
            "master_ip": body.master_ip,
            "updated_keys": list(updates.keys()),
        }

    # -------------------- #12 EDITOR PERFORMANCE & DAILY REPORTS --------------------
    @router.get("/api/reports/editors")
    async def api_editor_reports(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                return await compute_editor_performance(session, days=days)
        except (OSError, SQLAlchemyError):
            return {"days": days, "totals": {"total": 0, "completed": 0, "failed": 0, "breaking": 0, "views": 0, "mb": 0.0}, "editors": []}
        finally:
            await engine.dispose()

    @router.get("/api/reports/editors.csv")
    async def api_editor_reports_csv(days: int = Query(default=7, ge=1, le=90)) -> Response:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                report = await compute_editor_performance(session, days=days)
        finally:
            await engine.dispose()
        return Response(
            content=build_editor_report_csv(report),
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="nvp_editor_report_{days}d.csv"'},
        )

    @router.post("/api/reports/send-telegram")
    async def api_send_daily_report_telegram(days: int = Query(default=1, ge=1, le=30)) -> dict[str, Any]:
        settings = _cfg()
        if not (settings.telegram_bot_token and settings.telegram_admin_chat_id):
            raise HTTPException(status_code=400, detail="Configure Telegram Bot Token & Admin Chat ID in Tab 4 first.")
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                report = await compute_editor_performance(session, days=days)
        finally:
            await engine.dispose()
        text = build_daily_telegram_report(report)
        sent = await send_telegram_alert(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_admin_chat_id,
            message=text,
        )
        if not sent:
            raise HTTPException(status_code=502, detail="Failed to deliver report to Telegram.")
        return {"ok": True, "summary": text}

    # -------------------- #14 ADMIN 2FA (TOTP + TELEGRAM OTP) --------------------
    @router.get("/api/security/2fa/status")
    async def api_2fa_status() -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                cfg = (
                    await session.execute(
                        select(AdminTwoFactorConfig).where(AdminTwoFactorConfig.id == 1)
                    )
                ).scalar_one_or_none()
                if cfg is None:
                    return {"is_enabled": False, "method": "off"}
                return {"is_enabled": cfg.is_enabled, "method": cfg.method}
        except (OSError, SQLAlchemyError):
            return {"is_enabled": False, "method": "off"}
        finally:
            await engine.dispose()

    @router.post("/api/security/2fa/setup")
    async def api_2fa_setup(body: TwoFactorSetupRequest) -> dict[str, Any]:
        settings = _cfg()
        secret = generate_totp_secret() if body.method == "totp" else ""
        otp_code = generate_telegram_otp() if body.method == "telegram" else ""

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                cfg = (
                    await session.execute(
                        select(AdminTwoFactorConfig).where(AdminTwoFactorConfig.id == 1)
                    )
                ).scalar_one_or_none()
                if cfg is None:
                    cfg = AdminTwoFactorConfig(id=1)
                    session.add(cfg)
                if body.method == "off":
                    if cfg.is_enabled:
                        await verify_admin_2fa_if_enabled(session, body.otp_code)
                    cfg.is_enabled = False
                    cfg.method = "off"
                    cfg.totp_secret = None
                    cfg.otp_hash = None
                elif body.method == "totp":
                    cfg.method = "totp"
                    cfg.totp_secret = secret
                    cfg.is_enabled = False  # Activated after verifying first 6-digit code
                elif body.method == "telegram":
                    cfg.method = "telegram"
                    cfg.otp_hash = hash_otp(otp_code)
                    cfg.otp_expires_at = datetime.now(UTC) + timedelta(minutes=10)
                    cfg.is_enabled = False
                session.add(
                    AuditLog(
                        event_type="admin_2fa_setup",
                        severity="WARNING",
                        actor="dashboard",
                        message=f"Admin 2FA setup initiated (method={body.method})",
                    )
                )
        finally:
            await engine.dispose()

        if body.method == "totp":
            return {
                "ok": True,
                "method": "totp",
                "secret": secret,
                "otpauth_uri": build_otpauth_uri(secret),
            }
        if body.method == "telegram":
            sent = False
            if settings.telegram_bot_token and settings.telegram_admin_chat_id:
                sent = await send_telegram_alert(
                    bot_token=settings.telegram_bot_token,
                    chat_id=settings.telegram_admin_chat_id,
                    message=f"🔐 [Admin 2FA Setup] Verification OTP (valid 10m): {otp_code}",
                )
            return {
                "ok": True,
                "method": "telegram",
                "delivered_via": "telegram" if sent else "local_preview",
                "local_otp_preview": "" if sent else otp_code,
            }
        return {"ok": True, "method": "off", "is_enabled": False}

    @router.post("/api/security/2fa/verify-enable")
    async def api_2fa_verify_enable(body: TwoFactorVerifyRequest) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                cfg = (
                    await session.execute(
                        select(AdminTwoFactorConfig).where(AdminTwoFactorConfig.id == 1)
                    )
                ).scalar_one_or_none()
                if cfg is None or cfg.method == "off":
                    raise HTTPException(status_code=400, detail="Start 2FA setup first.")
                ok = False
                if cfg.method == "totp" and cfg.totp_secret:
                    ok = verify_totp(cfg.totp_secret, body.code)
                elif cfg.method == "telegram" and cfg.otp_hash and cfg.otp_expires_at:
                    ok = cfg.otp_expires_at >= datetime.now(UTC) and verify_otp_hash(
                        body.code, cfg.otp_hash
                    )
                if not ok:
                    raise HTTPException(status_code=400, detail="Invalid 6-digit verification code.")
                cfg.is_enabled = True
                cfg.otp_hash = None
                session.add(
                    AuditLog(
                        event_type="admin_2fa_enabled",
                        severity="INFO",
                        actor="dashboard",
                        message=f"Admin 2FA ENABLED successfully (method={cfg.method})",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "is_enabled": True, "method": cfg.method}

    @router.post("/api/security/2fa/send-otp")
    async def api_2fa_send_otp() -> dict[str, Any]:
        settings = _cfg()
        otp_code = generate_telegram_otp()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                cfg = (
                    await session.execute(
                        select(AdminTwoFactorConfig).where(AdminTwoFactorConfig.id == 1)
                    )
                ).scalar_one_or_none()
                if cfg is None or cfg.method != "telegram":
                    raise HTTPException(status_code=400, detail="Telegram 2FA is not configured.")
                cfg.otp_hash = hash_otp(otp_code)
                cfg.otp_expires_at = datetime.now(UTC) + timedelta(minutes=5)
        finally:
            await engine.dispose()

        sent = False
        if settings.telegram_bot_token and settings.telegram_admin_chat_id:
            sent = await send_telegram_alert(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_admin_chat_id,
                message=f"🔐 [Admin 2FA] One-time verification code (valid 5m): {otp_code}",
            )
        return {
            "ok": True,
            "delivered_via": "telegram" if sent else "local_preview",
            "local_otp_preview": "" if sent else otp_code,
        }

    # -------------------- USER-CONFIGURABLE LOCAL STORAGE AUTO-DELETE & GB LIMIT --------------------
    @router.get("/api/storage/status")
    async def api_storage_status() -> dict[str, Any]:
        """Return live local media disk usage (GB) vs user-configured max GB limit."""
        settings = _cfg()
        return await asyncio.to_thread(compute_local_storage_usage, settings, PROJECT_ROOT)

    @router.post("/api/storage/configure")
    async def api_storage_configure(body: StoragePolicyRequest) -> dict[str, Any]:
        """Save user's Local Auto-Delete toggle, Max Local Storage (GB), and Retention Hours."""
        env_path = PROJECT_ROOT / ".env"
        _upsert_env_key(
            env_path, "ENABLE_LOCAL_AUTO_DELETE", "true" if body.enable_local_auto_delete else "false"
        )
        _upsert_env_key(env_path, "MAX_LOCAL_STORAGE_GB", str(body.max_local_storage_gb))
        _upsert_env_key(env_path, "LOCAL_RETENTION_HOURS", str(body.local_retention_hours))

        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="storage_policy_updated",
                        actor="dashboard",
                        message=(
                            f"Updated local auto-delete={body.enable_local_auto_delete}, "
                            f"max={body.max_local_storage_gb} GB, retention={body.local_retention_hours}h"
                        ),
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return {
            "ok": True,
            "enable_local_auto_delete": body.enable_local_auto_delete,
            "max_local_storage_gb": body.max_local_storage_gb,
            "local_retention_hours": body.local_retention_hours,
        }

    @router.post("/api/storage/cleanup-now")
    async def api_storage_cleanup_now() -> dict[str, Any]:
        """Run local storage budget enforcement & completed file cleanup immediately."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await enforce_local_storage_budget(
                    session, settings, project_root=PROJECT_ROOT, force=True
                )
        finally:
            await engine.dispose()
        return {"ok": True, **res}

    return router
