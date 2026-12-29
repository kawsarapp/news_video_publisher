"""Security-hardened, local-only FastAPI backend for the production dashboard."""

from __future__ import annotations

import asyncio
import csv
import io
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, Response, StreamingResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import case, desc, func, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload

from publisher.ai.schemas import SEOOutput
from publisher.ai.seo_engine import ALLOWED_PLAYLIST_KEYS, generate_seo_metadata
from publisher.analytics_sync import sync_youtube_performance_metrics
from publisher.config import Settings, get_settings
from publisher.dashboard.accounts_routes import build_accounts_router
from publisher.dashboard.analytics import compute_analytics, get_jobs_progress, mask_secret
from publisher.dashboard.auth_routes import (
    SESSION_COOKIE,
    _resolve_session_secret,
    build_auth_router,
)
from publisher.dashboard.enterprise_routes import build_enterprise_router
from publisher.dashboard.sla import compute_editor_sla_report
from publisher.dashboard.thumb_routes import build_thumb_router
from publisher.db.models import AuditLog, JobStatus, VideoJob
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.maintenance import run_cross_platform_backup
from publisher.media.gpu_optimizer import detect_hardware_encoder
from publisher.notifications.telegram import send_telegram_alert
from publisher.queue.worker import KILL_SWITCH_KEY
from publisher.security.rbac import UserRole, has_required_role, verify_session_token
from publisher.security.sanitizer import sanitize_editor_text
from publisher.security.validator import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_VIDEO_EXTENSIONS,
    FileValidationError,
    ensure_within_directory,
    validate_incoming_file,
)
from publisher.self_heal import run_auto_heal
from publisher.uploaders.r2 import delete_object_from_r2, upload_file_to_r2
from publisher.watcher.daemon import enqueue_discovered_bundles

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9_-]+")


class SEOTestRequest(BaseModel):
    note: str = Field(min_length=3, max_length=4000)


class SEOEditRequest(BaseModel):
    title: str = Field(min_length=5, max_length=100)
    description: str = Field(min_length=10, max_length=4000)
    tags: list[str] = Field(default_factory=list, max_length=25)
    hashtags: list[str] = Field(default_factory=list, max_length=15)
    playlist_key: str = Field(default="general_news", max_length=64)
    facebook_caption: str = Field(min_length=5, max_length=2000)
    short_caption: str = Field(min_length=5, max_length=280)
    retry_now: bool = False


class ModeUpdateRequest(BaseModel):
    dry_run: bool
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "unlisted"


class BulkJobsRequest(BaseModel):
    action: Literal["retry", "delete", "boost_breaking", "approve"]
    job_ids: list[str] = Field(min_length=1, max_length=200)


class CredentialsUpdateRequest(BaseModel):
    ai_provider: Literal["gemini", "openai", "disabled"] | None = None
    ai_model: str | None = None
    ai_api_key: str | None = None
    youtube_privacy_status: Literal["private", "unlisted", "public"] | None = None
    facebook_page_id: str | None = None
    facebook_page_access_token: str | None = None
    r2_account_id: str | None = None
    r2_bucket: str | None = None
    r2_backup_bucket: str | None = None
    r2_access_key_id: str | None = None
    r2_secret_access_key: str | None = None
    enable_r2_staging: bool | None = None
    r2_auto_delete_after_upload: bool | None = None
    enable_gpu_optimize: bool | None = None
    enable_quality_guard: bool | None = None
    enable_loudness_normalize: bool | None = None
    enable_bilingual_subtitles: bool | None = None
    youtube_first_comment_template: str | None = None
    enable_local_auto_delete: bool | None = None
    max_local_storage_gb: float | None = Field(default=None, ge=1.0, le=5000.0)
    local_retention_hours: float | None = Field(default=None, ge=0.0, le=720.0)
    telegram_bot_token: str | None = None
    telegram_admin_chat_id: str | None = None
    tiktok_access_token: str | None = None
    x_api_key: str | None = None
    max_video_size_mb: int | None = Field(default=None, ge=1, le=20480)
    max_daily_uploads: int | None = Field(default=None, ge=1, le=10000)


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    content = env_path.read_text(encoding="utf-8") if env_path.is_file() else ""
    for key, value in updates.items():
        # Prevent newline injection into .env
        safe_val = value.replace("\r", "").replace("\n", "").strip()
        if " #" in safe_val and "'" not in safe_val:
            safe_val = f"'{safe_val}'"
        pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
        line = f"{key}={safe_val}"
        if pattern.search(content):
            # Use lambda replacement so Windows backslashes (\N, \U, \t, \1) are never parsed as regex escapes
            content = pattern.sub(lambda _m, rep=line: rep, content, count=1)
        else:
            content = (content.rstrip() + "\n" if content.strip() else "") + f"{line}\n"
    env_path.write_text(content, encoding="utf-8")


def _count_files(directory: Path) -> int:
    try:
        if not directory.is_dir():
            return 0
        return sum(1 for p in directory.iterdir() if p.is_file() and not p.name.startswith("."))
    except OSError:
        return 0


def _connection_badges(settings: Settings) -> dict[str, bool]:
    yt_ready = bool(
        settings.youtube_client_secret_path
        and settings.youtube_token_path
        and Path(settings.youtube_client_secret_path).is_file()
        and Path(settings.youtube_token_path).is_file()
    )
    r2_ready = bool(
        settings.r2_account_id
        and settings.r2_bucket
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
    )
    fb_ready = bool(settings.facebook_page_id and settings.facebook_page_access_token)
    tg_ready = bool(settings.telegram_bot_token and settings.telegram_admin_chat_id)
    ai_ready = bool(settings.ai_provider != "disabled" and settings.ai_api_key)
    return {
        "ai": ai_ready,
        "youtube": yt_ready,
        "r2": r2_ready,
        "facebook": fb_ready,
        "telegram": tg_ready,
    }


def create_dashboard_app(settings_override: Settings | None = None) -> FastAPI:
    """Create the local-only FastAPI dashboard application."""
    app = FastAPI(
        title="News Video Publisher — Local Dashboard",
        docs_url="/api/docs",
        redoc_url=None,
    )

    def _cfg() -> Settings:
        return settings_override or get_settings()

    _PUBLIC_API_PREFIXES = (
        "/api/auth/",
        "/api/oauth/google/callback",
        "/api/system/health",
        "/api/system/prereqs",
    )
    _ADMIN_API_PREFIXES = (
        "/api/config/",
        "/api/settings/",
        "/api/accounts",
        "/api/export-folders",
        "/api/oauth/",
        "/api/youtube-pool",
        "/api/security/2fa/",
        "/api/control/pause",
        "/api/control/resume",
        "/api/control/backup",
        "/api/cluster/",
        "/api/system/autostart",
        "/api/system/apply-update",
        "/api/storage/",
    )
    _CHIEF_API_PREFIXES = (
        "/api/analytics",
        "/api/reports/",
    )

    def _with_sec_headers(resp: Response) -> Response:
        resp.headers.setdefault("X-Content-Type-Options", "nosniff")
        resp.headers.setdefault("X-Frame-Options", "DENY")
        resp.headers.setdefault("Referrer-Policy", "same-origin")
        return resp

    @app.middleware("http")
    async def security_and_rbac_middleware(request: Request, call_next: Any) -> Response:
        path = request.url.path
        settings = _cfg()

        if (
            settings.dashboard_auth_enabled
            and path.startswith("/api/")
            and not any(path.startswith(p) for p in _PUBLIC_API_PREFIXES)
        ):
            token = request.cookies.get(SESSION_COOKIE, "")
            parsed = verify_session_token(token, _resolve_session_secret(settings))
            if parsed is None:
                return _with_sec_headers(
                    JSONResponse(
                        status_code=401,
                        content={"detail": "Authentication required. Please register or sign in."},
                    )
                )
            _username, role = parsed
            needs_admin = (
                any(path.startswith(p) for p in _ADMIN_API_PREFIXES)
                or path.endswith("/takedown")
                or (
                    request.method == "DELETE"
                    and path.startswith(("/api/jobs/", "/api/quarantine/"))
                )
            )
            needs_chief = any(path.startswith(p) for p in _CHIEF_API_PREFIXES) or path.endswith(
                "/approve"
            )
            if needs_admin and not has_required_role(role, UserRole.ADMIN):
                return _with_sec_headers(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Admin privileges required for this action."},
                    )
                )
            if needs_chief and not has_required_role(role, UserRole.CHIEF):
                return _with_sec_headers(
                    JSONResponse(
                        status_code=403,
                        content={"detail": "Chief or Admin privileges required for this action."},
                    )
                )

        response: Response = await call_next(request)
        return _with_sec_headers(response)

    app.include_router(build_accounts_router(settings_override))
    app.include_router(build_auth_router(settings_override))
    app.include_router(build_thumb_router(settings_override))
    app.include_router(build_enterprise_router(settings_override))

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return STATIC_INDEX.read_text(encoding="utf-8")

    @app.post("/api/system/auto-heal")
    async def api_system_auto_heal() -> dict[str, Any]:
        """Attempt automatic 1-click repair/reconnect of DB, Redis, folders, and schema."""
        return await run_auto_heal(PROJECT_ROOT, settings_override)

    @app.get("/api/system/health")
    async def api_system_health() -> dict[str, Any]:
        """Run a comprehensive real-time health check across DB, Redis, disk, folders, and APIs."""
        settings = _cfg()
        checks: list[dict[str, Any]] = []

        # 1. PostgreSQL check with latency
        t0 = time.monotonic()
        pg_ok = False
        pg_detail = ""
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                total = (await session.execute(select(func.count(VideoJob.id)))).scalar_one()
                pg_ok = True
                pg_detail = f"Connected ({total} jobs)"
        except (OSError, SQLAlchemyError) as exc:
            pg_detail = f"Offline ({exc}) — click Auto-Fix & Reconnect"
        finally:
            await engine.dispose()
        checks.append(
            {
                "name": "PostgreSQL 16",
                "ok": pg_ok,
                "latency_ms": round((time.monotonic() - t0) * 1000, 1),
                "detail": pg_detail,
            }
        )

        # 2. Redis check with latency + Live Watcher/Worker Heartbeats
        t1 = time.monotonic()
        redis_ok = False
        redis_detail = ""
        watcher_hb = None
        worker_hb = None
        try:
            redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2)
            await redis.ping()
            paused = await redis.get(KILL_SWITCH_KEY)
            watcher_hb = await redis.get("nvp:heartbeat:watcher")
            worker_hb = await redis.get("nvp:heartbeat:worker")
            await redis.aclose()
            redis_ok = True
            redis_detail = "PAUSED (Kill Switch ON)" if paused in (b"1", "1") else "RUNNING"
        except (OSError, RedisError) as exc:
            redis_detail = f"Offline ({exc})"
        checks.append(
            {
                "name": "Redis 7 Queue",
                "ok": redis_ok,
                "latency_ms": round((time.monotonic() - t1) * 1000, 1),
                "detail": redis_detail,
            }
        )
        checks.append(
            {
                "name": "Background Watcher",
                "ok": bool(watcher_hb),
                "latency_ms": 0.0,
                "detail": (
                    f"Heartbeat OK ({watcher_hb.decode() if isinstance(watcher_hb, bytes) else watcher_hb})"
                    if watcher_hb
                    else "No recent heartbeat (check nvp-watcher)"
                ),
            }
        )
        checks.append(
            {
                "name": "Background ARQ Worker",
                "ok": bool(worker_hb),
                "latency_ms": 0.0,
                "detail": (
                    f"Heartbeat OK ({worker_hb.decode() if isinstance(worker_hb, bytes) else worker_hb})"
                    if worker_hb
                    else "No recent heartbeat (check nvp-worker)"
                ),
            }
        )

        # 3. Export Inbox folder check
        inbox = settings.inbox_dir
        if not inbox.is_absolute():
            inbox = (PROJECT_ROOT / inbox).resolve()
        try:
            inbox_ok = inbox.is_dir()
        except OSError:
            inbox_ok = False
        checks.append(
            {
                "name": "Export Inbox Folder",
                "ok": inbox_ok,
                "latency_ms": 0.0,
                "detail": f"{inbox} ({_count_files(inbox)} files)" if inbox_ok else f"Missing: {inbox}",
            }
        )

        # 4. Disk Space check
        disk_target = settings.processing_dir if settings.processing_dir.is_dir() else Path.cwd()
        disk = shutil.disk_usage(disk_target)
        free_gb = round(disk.free / (1024**3), 1)
        used_pct = round((disk.used / disk.total) * 100, 1) if disk.total else 0.0
        checks.append(
            {
                "name": "Disk Storage",
                "ok": used_pct < 90.0,
                "latency_ms": 0.0,
                "detail": f"{free_gb} GB free ({used_pct}% used)",
            }
        )

        # 5. FFmpeg & GPU check
        ffmpeg_ok = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
        checks.append(
            {
                "name": "FFmpeg & GPU",
                "ok": ffmpeg_ok,
                "latency_ms": 0.0,
                "detail": f"Encoder: {detect_hardware_encoder()}" if ffmpeg_ok else "FFmpeg missing",
            }
        )

        # 6. Configured Integrations summary
        badges = _connection_badges(settings)
        checks.append(
            {
                "name": "AI SEO Provider",
                "ok": badges["ai"],
                "latency_ms": 0.0,
                "detail": f"{settings.ai_provider} / {settings.ai_model}" if badges["ai"] else "API key not set",
            }
        )
        checks.append(
            {
                "name": "YouTube OAuth",
                "ok": badges["youtube"],
                "latency_ms": 0.0,
                "detail": "Token ready" if badges["youtube"] else "Connect in Tab 2",
            }
        )
        checks.append(
            {
                "name": "Cloudflare R2",
                "ok": badges["r2"],
                "latency_ms": 0.0,
                "detail": (
                    f"Staging {'ON' if settings.enable_r2_staging else 'OFF (Backup ready)'}"
                    if badges["r2"]
                    else "Optional — Not configured"
                ),
            }
        )

        overall_ok = pg_ok and redis_ok and inbox_ok and ffmpeg_ok
        return {"overall_ok": overall_ok, "checks": checks}

    @app.get("/api/system/prereqs")
    async def api_system_prereqs() -> dict[str, Any]:
        """Report installed local system prerequisites (Python, uv, FFmpeg, Docker, DDEV, GPU)."""
        import platform
        import sys

        tools = {
            "python": True,
            "uv": bool(shutil.which("uv")),
            "ffmpeg": bool(shutil.which("ffmpeg")),
            "ffprobe": bool(shutil.which("ffprobe")),
            "docker": bool(shutil.which("docker")),
            "ddev": bool(shutil.which("ddev")),
        }
        return {
            "os": platform.system(),
            "python_version": sys.version.split()[0],
            "gpu_encoder": detect_hardware_encoder(),
            "tools": tools,
        }

    @app.get("/api/overview")
    async def api_overview() -> dict[str, Any]:
        settings = _cfg()
        redis_state = "UNREACHABLE"
        paused = False
        try:
            redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2)
            val = await redis.get(KILL_SWITCH_KEY)
            await redis.aclose()
            paused = val in (b"1", "1")
            redis_state = "PAUSED" if paused else "RUNNING"
        except (OSError, RedisError):
            redis_state = "UNREACHABLE"

        counts: dict[str, int] = {status.value: 0 for status in JobStatus}
        db_ok = True
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                rows = await session.execute(
                    select(VideoJob.status, func.count(VideoJob.id)).group_by(VideoJob.status)
                )
                for status_val, cnt in rows.all():
                    counts[status_val.value] = int(cnt)
        except (OSError, SQLAlchemyError):
            db_ok = False
        finally:
            await engine.dispose()

        disk_target = settings.processing_dir if settings.processing_dir.is_dir() else Path.cwd()
        disk = shutil.disk_usage(disk_target)
        disk_free_gb = round(disk.free / (1024**3), 1)
        disk_used_pct = round((disk.used / disk.total) * 100, 1) if disk.total else 0.0

        return {
            "environment": settings.environment,
            "dry_run": settings.dry_run,
            "ai_provider": settings.ai_provider,
            "ai_model": settings.ai_model,
            "youtube_privacy": settings.youtube_privacy_status,
            "redis_state": redis_state,
            "paused": paused,
            "db_ok": db_ok,
            "folders": {
                "inbox": _count_files(settings.inbox_dir),
                "processing": _count_files(settings.processing_dir),
                "completed": _count_files(settings.completed_dir),
                "quarantine": _count_files(settings.quarantine_dir),
                "backups": _count_files(settings.backup_dir),
            },
            "disk": {"free_gb": disk_free_gb, "used_pct": disk_used_pct},
            "inbox_files": _count_files(settings.inbox_dir),
            "connections": _connection_badges(settings),
            "counts": counts,
            "total_jobs": sum(counts.values()),
            "playlist_keys": list(ALLOWED_PLAYLIST_KEYS),
        }

    @app.get("/api/analytics")
    async def api_analytics() -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                data = await compute_analytics(session)
        except (OSError, SQLAlchemyError):
            data = {
                "daily": [],
                "platforms": {},
                "playlists": [],
                "total_mb_7d": 0.0,
                "success_rate_pct": 100.0,
                "youtube_uploads_today": 0,
                "youtube_estimated_units_today": 0,
            }
        finally:
            await engine.dispose()
        data["max_daily_uploads"] = settings.max_daily_uploads
        return data

    @app.post("/api/analytics/sync-youtube")
    async def api_sync_youtube_metrics() -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await sync_youtube_performance_metrics(session, settings)
        finally:
            await engine.dispose()
        return {"ok": True, **res}

    @app.get("/api/sla")
    async def api_editor_sla(days: int = Query(default=7, ge=1, le=90)) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                return await compute_editor_sla_report(session, days=days)
        finally:
            await engine.dispose()

    @app.get("/api/events")
    async def api_events_sse() -> StreamingResponse:
        """Real-time Server-Sent Events stream for lightweight live dashboard updates."""

        async def _stream():
            while True:
                yield f"data: {{\"ts\": \"{int(time.time())}\"}}\n\n"
                await asyncio.sleep(5)

        return StreamingResponse(_stream(), media_type="text/event-stream")

    @app.post("/api/jobs/bulk")
    async def api_bulk_jobs(body: BulkJobsRequest) -> dict[str, Any]:
        """Bulk Approve, Retry, Breaking Boost, or Delete selected jobs with AuditLog."""
        settings = _cfg()
        affected = 0
        enqueue_ids: list[str] = []
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                jobs = (
                    await session.execute(select(VideoJob).where(VideoJob.id.in_(body.job_ids)))
                ).scalars().all()
                for job in jobs:
                    if body.action == "delete":
                        await session.delete(job)
                        affected += 1
                    elif body.action == "approve":
                        job.status = JobStatus.PENDING
                        job.approval_reason = "APPROVED"
                        enqueue_ids.append(job.id)
                        affected += 1
                    elif body.action == "retry":
                        job.status = JobStatus.PENDING
                        job.retry_count += 1
                        job.error_message = None
                        enqueue_ids.append(job.id)
                        affected += 1
                    elif body.action == "boost_breaking":
                        job.priority = 10
                        affected += 1
                session.add(
                    AuditLog(
                        event_type=f"bulk_jobs_{body.action}",
                        severity="WARNING" if body.action == "delete" else "INFO",
                        actor="dashboard",
                        message=f"Bulk {body.action} applied to {affected} job(s)",
                    )
                )
        finally:
            await engine.dispose()

        if enqueue_ids:
            try:
                redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
                try:
                    for jid in enqueue_ids:
                        await redis_pool.enqueue_job("process_video_job", jid)
                finally:
                    await redis_pool.close()
            except (OSError, RedisError):
                pass

        return {"ok": True, "action": body.action, "affected": affected}

    @app.post("/api/jobs/{job_id}/cancel")
    async def api_cancel_job(job_id: str) -> dict[str, Any]:
        """Cancel an active or pending job cleanly."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                job = res.scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                job.status = JobStatus.PAUSED
                job.error_message = "Cancelled by user from dashboard"
                session.add(
                    AuditLog(
                        event_type="job_cancelled",
                        severity="WARNING",
                        job_id=job.id,
                        actor="dashboard",
                        message=f"Cancelled job {job.bundle_name}",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "job_id": job_id, "status": "cancelled"}

    @app.post("/api/jobs/{job_id}/approve")
    async def api_approve_job(job_id: str) -> dict[str, Any]:
        """Chief approves a sensitive news job held in PENDING_APPROVAL and enqueues it."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                job = res.scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                job.status = JobStatus.PENDING
                job.approval_reason = "APPROVED"
                session.add(
                    AuditLog(
                        event_type="job_approved",
                        job_id=job.id,
                        actor="chief",
                        message=f"Chief approved sensitive job {job.bundle_name}",
                    )
                )
        finally:
            await engine.dispose()

        redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        try:
            await redis_pool.enqueue_job("process_video_job", job_id)
        finally:
            await redis_pool.close()
        return {"ok": True, "job_id": job_id}

    def _is_dry_run_job(job: VideoJob) -> bool:
        if not job.uploads:
            return False
        return all(
            (u.remote_id or "").startswith(("dryrun_", "dryrun-"))
            or (u.remote_url or "").startswith("dryrun://")
            for u in job.uploads
        )

    @app.get("/api/jobs")
    async def api_jobs(
        status: str | None = Query(default=None),
        q: str | None = Query(default=None),
        route_tag: str | None = Query(default=None),
        sort: Literal["breaking", "newest", "largest", "failed_first"] = Query(default="breaking"),
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                base_stmt = select(VideoJob)
                count_stmt = select(func.count(VideoJob.id))

                if status and status != "all":
                    try:
                        st_enum = JobStatus(status)
                        base_stmt = base_stmt.where(VideoJob.status == st_enum)
                        count_stmt = count_stmt.where(VideoJob.status == st_enum)
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail="Invalid status filter") from exc

                if route_tag and route_tag != "all":
                    base_stmt = base_stmt.where(VideoJob.route_tag == route_tag)
                    count_stmt = count_stmt.where(VideoJob.route_tag == route_tag)

                if q and q.strip():
                    like = f"%{q.strip()}%"
                    cond = VideoJob.bundle_name.ilike(like) | VideoJob.editor_raw_text.ilike(like)
                    base_stmt = base_stmt.where(cond)
                    count_stmt = count_stmt.where(cond)

                total = int((await session.execute(count_stmt)).scalar_one())
                total_pages = max(1, (total + page_size - 1) // page_size)
                safe_page = min(page, total_pages)
                offset = (safe_page - 1) * page_size

                if sort == "newest":
                    order_cols = (desc(VideoJob.created_at),)
                elif sort == "largest":
                    order_cols = (desc(VideoJob.file_size_bytes), desc(VideoJob.created_at))
                elif sort == "failed_first":
                    fail_rank = case(
                        (VideoJob.status.in_([JobStatus.FAILED, JobStatus.PARTIAL_FAILED, JobStatus.DLQ]), 0),
                        else_=1,
                    )
                    order_cols = (fail_rank, desc(VideoJob.created_at))
                else:
                    order_cols = (desc(VideoJob.priority), desc(VideoJob.created_at))

                stmt = (
                    base_stmt.options(selectinload(VideoJob.uploads))
                    .order_by(*order_cols)
                    .offset(offset)
                    .limit(page_size)
                )

                jobs = (await session.execute(stmt)).scalars().all()

                # Status counts for quick-filter chips & available route tags
                sc_rows = (
                    await session.execute(
                        select(VideoJob.status, func.count(VideoJob.id)).group_by(VideoJob.status)
                    )
                ).all()
                status_counts: dict[str, int] = {s.value: 0 for s in JobStatus}
                for st_val, cnt in sc_rows:
                    status_counts[st_val.value] = int(cnt)
                status_counts["all"] = sum(status_counts.values())

                route_rows = (
                    await session.execute(
                        select(VideoJob.route_tag).distinct().order_by(VideoJob.route_tag)
                    )
                ).scalars().all()
                available_routes = [r for r in route_rows if r]

                progress_map = await get_jobs_progress(settings.redis_url, [j.id for j in jobs])
                items = [
                    {
                        "id": j.id,
                        "bundle_name": j.bundle_name,
                        "status": j.status.value,
                        "priority": j.priority,
                        "route_tag": j.route_tag or "all",
                        "is_dry_run": _is_dry_run_job(j),
                        "sha256": j.sha256_hash,
                        "sha256_short": j.sha256_hash[:12],
                        "file_size_mb": round(j.file_size_bytes / (1024 * 1024), 2),
                        "title": (j.seo_payload or {}).get("title") or j.bundle_name,
                        "playlist_key": (j.seo_payload or {}).get("playlist_key") or "general_news",
                        "editor_raw_text": j.editor_raw_text,
                        "seo_payload": j.seo_payload,
                        "retry_count": j.retry_count,
                        "error_message": j.error_message,
                        "created_at": j.created_at.isoformat(),
                        "progress": progress_map.get(
                            j.id,
                            {
                                "percent": 100 if j.status == JobStatus.COMPLETED else 0,
                                "stage": j.status.value,
                            },
                        ),
                        "uploads": [
                            {
                                "platform": u.platform.value,
                                "status": u.status.value,
                                "remote_id": u.remote_id,
                                "remote_url": u.remote_url,
                                "attempts": u.attempts,
                                "last_error": u.last_error,
                            }
                            for u in j.uploads
                        ],
                    }
                    for j in jobs
                ]
        except (OSError, SQLAlchemyError):
            return {
                "items": [],
                "db_ok": False,
                "page": 1,
                "page_size": page_size,
                "total": 0,
                "total_pages": 1,
                "status_counts": {},
                "available_routes": [],
            }
        finally:
            await engine.dispose()
        return {
            "items": items,
            "db_ok": True,
            "page": safe_page,
            "page_size": page_size,
            "total": total,
            "total_pages": total_pages,
            "status_counts": status_counts,
            "available_routes": available_routes,
        }

    @app.get("/api/jobs/export.csv")
    async def api_export_jobs_csv(
        status: str | None = Query(default=None),
        q: str | None = Query(default=None),
        route_tag: str | None = Query(default=None),
    ) -> Response:
        """Export filtered queue jobs as UTF-8 BOM CSV (opens Bangla cleanly in Windows Excel)."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        rows_out: list[list[Any]] = []
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                stmt = select(VideoJob).options(selectinload(VideoJob.uploads))
                if status and status != "all":
                    try:
                        stmt = stmt.where(VideoJob.status == JobStatus(status))
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail="Invalid status filter") from exc
                if route_tag and route_tag != "all":
                    stmt = stmt.where(VideoJob.route_tag == route_tag)
                if q and q.strip():
                    like = f"%{q.strip()}%"
                    stmt = stmt.where(
                        VideoJob.bundle_name.ilike(like) | VideoJob.editor_raw_text.ilike(like)
                    )
                stmt = stmt.order_by(desc(VideoJob.created_at)).limit(1000)
                jobs = (await session.execute(stmt)).scalars().all()
                for j in jobs:
                    title = (j.seo_payload or {}).get("title") or j.bundle_name
                    playlist = (j.seo_payload or {}).get("playlist_key") or "general_news"
                    urls = " | ".join(
                        f"{u.platform.value}:{u.remote_url or u.status.value}" for u in j.uploads
                    )
                    rows_out.append(
                        [
                            j.id,
                            j.created_at.isoformat(),
                            title,
                            j.bundle_name,
                            j.status.value,
                            "SIMULATED" if _is_dry_run_job(j) else "LIVE",
                            j.priority,
                            j.route_tag or "all",
                            playlist,
                            round(j.file_size_bytes / (1024 * 1024), 2),
                            urls,
                            j.error_message or "",
                        ]
                    )
        finally:
            await engine.dispose()

        buf = io.StringIO()
        writer = csv.writer(buf)
        writer.writerow(
            [
                "Job ID",
                "Created At",
                "AI Title",
                "Bundle Name",
                "Status",
                "Mode",
                "Priority",
                "Route Tag",
                "Playlist",
                "Size (MB)",
                "Platform Links",
                "Error Message",
            ]
        )
        writer.writerows(rows_out)
        # UTF-8 BOM ensures Windows Microsoft Excel renders Bangla UTF-8 without corruption
        csv_bytes = ("\ufeff" + buf.getvalue()).encode("utf-8")
        return Response(
            content=csv_bytes,
            media_type="text/csv; charset=utf-8",
            headers={"Content-Disposition": 'attachment; filename="nvp_queue_export.csv"'},
        )

    @app.post("/api/jobs/{job_id}/boost")
    async def api_boost_job(job_id: str) -> dict[str, Any]:
        """Promote a job to Breaking News priority (priority=10)."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                job = (
                    await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                ).scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                job.priority = 10
                session.add(
                    AuditLog(
                        event_type="job_priority_boosted",
                        job_id=job.id,
                        actor="dashboard",
                        message=f"Boosted {job.bundle_name} to BREAKING priority (10)",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "job_id": job_id, "priority": 10}

    @app.patch("/api/jobs/{job_id}/seo")
    async def api_edit_job_seo(job_id: str, body: SEOEditRequest) -> dict[str, Any]:
        """Edit a job's SEO metadata (validated through strict SEOOutput schema)."""
        settings = _cfg()
        validated = SEOOutput(
            title=body.title,
            description=body.description,
            tags=body.tags,
            hashtags=body.hashtags,
            playlist_key=(
                body.playlist_key if body.playlist_key in ALLOWED_PLAYLIST_KEYS else "general_news"
            ),
            facebook_caption=body.facebook_caption,
            short_caption=body.short_caption,
        )
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                job = res.scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                job.seo_payload = validated.model_dump()
                if body.retry_now:
                    job.status = JobStatus.PENDING
                    job.retry_count += 1
                    job.error_message = None
                session.add(
                    AuditLog(
                        event_type="job_seo_edited",
                        job_id=job.id,
                        actor="dashboard",
                        message=f"Edited SEO for {job.bundle_name} (retry={body.retry_now})",
                    )
                )
        finally:
            await engine.dispose()

        if body.retry_now:
            redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
            try:
                await redis_pool.enqueue_job("process_video_job", job_id)
            finally:
                await redis_pool.close()

        return {"ok": True, "job_id": job_id, "seo": validated.model_dump()}

    @app.delete("/api/jobs/{job_id}")
    async def api_delete_job(job_id: str) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                job = res.scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                name = job.bundle_name
                await session.delete(job)
                session.add(
                    AuditLog(
                        event_type="job_deleted",
                        severity="WARNING",
                        actor="dashboard",
                        message=f"Deleted job record {name} ({job_id})",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "deleted": job_id}

    @app.post("/api/jobs/{job_id}/retry")
    async def api_retry_job(job_id: str) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                res = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                job = res.scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                job.status = JobStatus.PENDING
                job.retry_count += 1
                job.error_message = None
                session.add(
                    AuditLog(
                        event_type="job_retry_requested",
                        job_id=job.id,
                        actor="dashboard",
                        message=f"Retry #{job.retry_count} triggered for {job.bundle_name}",
                    )
                )
        finally:
            await engine.dispose()

        redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        try:
            await redis_pool.enqueue_job("process_video_job", job_id)
        finally:
            await redis_pool.close()
        return {"ok": True, "job_id": job_id}

    @app.get("/api/config/masked")
    async def api_config_masked() -> dict[str, Any]:
        """Return non-sensitive settings and masked previews of secrets."""
        s = _cfg()
        return {
            "ai_provider": s.ai_provider,
            "ai_model": s.ai_model,
            "ai_api_key_masked": mask_secret(s.ai_api_key),
            "youtube_privacy_status": s.youtube_privacy_status,
            "youtube_connected": _connection_badges(s)["youtube"],
            "facebook_page_id": s.facebook_page_id,
            "facebook_token_masked": mask_secret(s.facebook_page_access_token),
            "r2_account_id": s.r2_account_id,
            "r2_bucket": s.r2_bucket,
            "r2_backup_bucket": s.r2_backup_bucket,
            "r2_access_key_masked": mask_secret(s.r2_access_key_id),
            "r2_secret_key_masked": mask_secret(s.r2_secret_access_key),
            "enable_r2_staging": s.enable_r2_staging,
            "r2_auto_delete_after_upload": s.r2_auto_delete_after_upload,
            "enable_gpu_optimize": s.enable_gpu_optimize,
            "enable_quality_guard": s.enable_quality_guard,
            "enable_loudness_normalize": s.enable_loudness_normalize,
            "enable_bilingual_subtitles": s.enable_bilingual_subtitles,
            "youtube_first_comment_template": s.youtube_first_comment_template,
            "enable_local_auto_delete": s.enable_local_auto_delete,
            "max_local_storage_gb": s.max_local_storage_gb,
            "local_retention_hours": s.local_retention_hours,
            "telegram_admin_chat_id": s.telegram_admin_chat_id,
            "telegram_bot_token_masked": mask_secret(s.telegram_bot_token),
            "tiktok_token_masked": mask_secret(s.tiktok_access_token),
            "x_api_key_masked": mask_secret(s.x_api_key),
            "max_video_size_mb": s.max_video_size_mb,
            "max_daily_uploads": s.max_daily_uploads,
        }

    @app.post("/api/config/credentials")
    async def api_update_credentials(body: CredentialsUpdateRequest) -> dict[str, Any]:
        """Safely update provided API keys and settings in local `.env` (ignores blanks)."""
        mapping = {
            "ai_provider": "AI_PROVIDER",
            "ai_model": "AI_MODEL",
            "ai_api_key": "AI_API_KEY",
            "youtube_privacy_status": "YOUTUBE_PRIVACY_STATUS",
            "facebook_page_id": "FACEBOOK_PAGE_ID",
            "facebook_page_access_token": "FACEBOOK_PAGE_ACCESS_TOKEN",
            "r2_account_id": "R2_ACCOUNT_ID",
            "r2_bucket": "R2_BUCKET",
            "r2_backup_bucket": "R2_BACKUP_BUCKET",
            "r2_access_key_id": "R2_ACCESS_KEY_ID",
            "r2_secret_access_key": "R2_SECRET_ACCESS_KEY",
            "enable_r2_staging": "ENABLE_R2_STAGING",
            "r2_auto_delete_after_upload": "R2_AUTO_DELETE_AFTER_UPLOAD",
            "enable_gpu_optimize": "ENABLE_GPU_OPTIMIZE",
            "enable_quality_guard": "ENABLE_QUALITY_GUARD",
            "enable_loudness_normalize": "ENABLE_LOUDNESS_NORMALIZE",
            "enable_bilingual_subtitles": "ENABLE_BILINGUAL_SUBTITLES",
            "youtube_first_comment_template": "YOUTUBE_FIRST_COMMENT_TEMPLATE",
            "enable_local_auto_delete": "ENABLE_LOCAL_AUTO_DELETE",
            "max_local_storage_gb": "MAX_LOCAL_STORAGE_GB",
            "local_retention_hours": "LOCAL_RETENTION_HOURS",
            "telegram_bot_token": "TELEGRAM_BOT_TOKEN",
            "telegram_admin_chat_id": "TELEGRAM_ADMIN_CHAT_ID",
            "tiktok_access_token": "TIKTOK_ACCESS_TOKEN",
            "x_api_key": "X_API_KEY",
            "max_video_size_mb": "MAX_VIDEO_SIZE_MB",
            "max_daily_uploads": "MAX_DAILY_UPLOADS",
        }
        updates: dict[str, str] = {}
        data = body.model_dump(exclude_none=True)
        for field_name, env_key in mapping.items():
            if field_name in data:
                raw_val = data[field_name]
                if isinstance(raw_val, bool):
                    updates[env_key] = "true" if raw_val else "false"
                else:
                    val = str(raw_val).strip()
                    if val:
                        updates[env_key] = val

        if not updates:
            return {"ok": True, "updated_keys": []}

        _upsert_env_file(PROJECT_ROOT / ".env", updates)

        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="credentials_updated",
                        severity="WARNING",
                        actor="dashboard",
                        message=f"Updated settings keys: {', '.join(sorted(updates.keys()))}",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "updated_keys": sorted(updates.keys())}

    @app.post("/api/config/test-r2")
    async def api_test_r2() -> dict[str, Any]:
        settings = _cfg()
        if not _connection_badges(settings)["r2"]:
            raise HTTPException(status_code=400, detail="R2 credentials not configured.")
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tmp:
            tmp.write("dashboard-r2-probe")
            tmp_path = Path(tmp.name)
        key = "_healthcheck/dashboard_probe.txt"
        try:
            upload_file_to_r2(
                local_path=tmp_path,
                object_key=key,
                bucket=settings.r2_bucket,
                account_id=settings.r2_account_id,
                access_key_id=settings.r2_access_key_id,
                secret_access_key=settings.r2_secret_access_key,
                content_type="text/plain",
            )
            delete_object_from_r2(
                object_key=key,
                bucket=settings.r2_bucket,
                account_id=settings.r2_account_id,
                access_key_id=settings.r2_access_key_id,
                secret_access_key=settings.r2_secret_access_key,
            )
        finally:
            tmp_path.unlink(missing_ok=True)
        return {"ok": True, "bucket": settings.r2_bucket}

    @app.post("/api/config/test-telegram")
    async def api_test_telegram() -> dict[str, Any]:
        settings = _cfg()
        sent = await send_telegram_alert(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_admin_chat_id,
            message="[News Video Publisher] Test alert from Local Dashboard.",
        )
        if not sent:
            raise HTTPException(status_code=400, detail="Telegram not configured or failed.")
        return {"ok": True}

    @app.post("/api/inbox/upload")
    async def api_inbox_upload(
        video: Annotated[UploadFile, File(...)],
        note: Annotated[str, Form()] = "",
        thumbnail: Annotated[UploadFile | None, File()] = None,
    ) -> dict[str, Any]:
        """Accept a video + optional note/thumbnail from the local dashboard into inbox."""
        settings = _cfg()
        settings.ensure_directories()

        orig_name = Path(video.filename or "upload.mp4").name
        ext = Path(orig_name).suffix.lower()
        if ext not in ALLOWED_VIDEO_EXTENSIONS:
            raise HTTPException(status_code=400, detail=f"Unsupported video extension: {ext}")

        stem = SAFE_STEM_RE.sub("_", Path(orig_name).stem).strip("_") or "news_video"
        video_dst = settings.inbox_dir / f"{stem}{ext}"
        counter = 1
        while video_dst.exists():
            video_dst = settings.inbox_dir / f"{stem}_{counter}{ext}"
            counter += 1
        final_stem = video_dst.stem

        max_bytes = settings.max_video_size_mb * 1024 * 1024
        written = 0
        chunk_bytes = 8 * 1024 * 1024  # 8 MB streaming chunks (safe for 15 GB+ files)
        try:
            with video_dst.open("wb") as out_handle:
                while chunk := await video.read(chunk_bytes):
                    written += len(chunk)
                    if written > max_bytes:
                        raise HTTPException(
                            status_code=413,
                            detail=f"File exceeds MAX_VIDEO_SIZE_MB ({settings.max_video_size_mb} MB)",
                        )
                    out_handle.write(chunk)
        except HTTPException:
            video_dst.unlink(missing_ok=True)
            raise

        try:
            validate_incoming_file(
                video_dst,
                settings.inbox_dir,
                max_video_size_mb=settings.max_video_size_mb,
                verify_hash=False,
            )
        except FileValidationError as exc:
            video_dst.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        cleaned_note = sanitize_editor_text(note)
        if cleaned_note:
            (settings.inbox_dir / f"{final_stem}.txt").write_text(cleaned_note, encoding="utf-8")

        if thumbnail is not None and thumbnail.filename:
            t_ext = Path(thumbnail.filename).suffix.lower()
            if t_ext in ALLOWED_IMAGE_EXTENSIONS:
                thumb_dst = settings.inbox_dir / f"{final_stem}{t_ext}"
                thumb_dst.write_bytes(await thumbnail.read())
                try:
                    validate_incoming_file(
                        thumb_dst,
                        settings.inbox_dir,
                        max_image_size_mb=settings.max_image_size_mb,
                        verify_hash=False,
                    )
                except FileValidationError:
                    thumb_dst.unlink(missing_ok=True)

        queued, skipped = await enqueue_discovered_bundles(settings)
        return {"ok": True, "bundle": final_stem, "queued": queued, "skipped": skipped}

    @app.get("/api/quarantine")
    async def api_quarantine_list() -> dict[str, Any]:
        settings = _cfg()
        items: list[dict[str, Any]] = []
        if settings.quarantine_dir.is_dir():
            for p in sorted(settings.quarantine_dir.iterdir(), reverse=True):
                if p.is_file() and not p.name.startswith("."):
                    st = p.stat()
                    items.append({"name": p.name, "size_kb": round(st.st_size / 1024, 1)})
        return {"items": items}

    @app.delete("/api/quarantine/{filename}")
    async def api_quarantine_delete(filename: str) -> dict[str, Any]:
        settings = _cfg()
        try:
            target = ensure_within_directory(
                settings.quarantine_dir / filename, settings.quarantine_dir
            )
        except FileValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not target.is_file():
            raise HTTPException(status_code=404, detail="File not found")
        target.unlink()
        return {"ok": True, "deleted": filename}

    @app.get("/api/backups")
    async def api_backups_list() -> dict[str, Any]:
        settings = _cfg()
        items: list[dict[str, Any]] = []
        if settings.backup_dir.is_dir():
            for p in sorted(settings.backup_dir.iterdir(), reverse=True):
                if p.is_file() and p.name.endswith(".sql.gz"):
                    st = p.stat()
                    items.append({"name": p.name, "size_kb": round(st.st_size / 1024, 1)})
        return {"items": items[:20]}

    @app.post("/api/control/backup")
    async def api_trigger_backup() -> dict[str, Any]:
        settings = _cfg()
        try:
            res = await asyncio.to_thread(run_cross_platform_backup, settings, PROJECT_ROOT)
        except (OSError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)[:400]) from exc
        return {"ok": True, **res}

    @app.post("/api/settings/mode")
    async def api_update_mode(body: ModeUpdateRequest) -> dict[str, Any]:
        _upsert_env_file(
            PROJECT_ROOT / ".env",
            {
                "DRY_RUN": "true" if body.dry_run else "false",
                "YOUTUBE_PRIVACY_STATUS": body.youtube_privacy_status,
            },
        )
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="settings_mode_updated",
                        severity="WARNING" if not body.dry_run else "INFO",
                        actor="dashboard",
                        message=(
                            f"Updated DRY_RUN={body.dry_run}, "
                            f"YOUTUBE_PRIVACY_STATUS={body.youtube_privacy_status}"
                        ),
                    )
                )
        finally:
            await engine.dispose()
        return {
            "ok": True,
            "dry_run": body.dry_run,
            "youtube_privacy_status": body.youtube_privacy_status,
        }

    @app.get("/api/logs")
    async def api_logs(limit: int = Query(default=40, ge=1, le=200)) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                stmt = select(AuditLog).order_by(desc(AuditLog.created_at)).limit(limit)
                logs = (await session.execute(stmt)).scalars().all()
                items = [
                    {
                        "id": row.id,
                        "event_type": row.event_type,
                        "severity": row.severity,
                        "job_id": row.job_id,
                        "actor": row.actor,
                        "message": row.message,
                        "created_at": row.created_at.isoformat(),
                    }
                    for row in logs
                ]
        except (OSError, SQLAlchemyError):
            return {"items": [], "db_ok": False}
        finally:
            await engine.dispose()
        return {"items": items, "db_ok": True}

    @app.post("/api/control/pause")
    async def api_pause() -> dict[str, Any]:
        settings = _cfg()
        redis = Redis.from_url(settings.redis_url)
        try:
            await redis.set(KILL_SWITCH_KEY, "1")
        finally:
            await redis.aclose()

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="kill_switch_paused",
                        severity="WARNING",
                        actor="dashboard",
                        message="Kill switch activated from local dashboard",
                    )
                )
        finally:
            await engine.dispose()
        return {"paused": True, "redis_state": "PAUSED"}

    @app.post("/api/control/resume")
    async def api_resume() -> dict[str, Any]:
        settings = _cfg()
        redis = Redis.from_url(settings.redis_url)
        try:
            await redis.delete(KILL_SWITCH_KEY)
        finally:
            await redis.aclose()

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="kill_switch_resumed",
                        severity="INFO",
                        actor="dashboard",
                        message="Kill switch cleared from local dashboard",
                    )
                )
        finally:
            await engine.dispose()
        return {"paused": False, "redis_state": "RUNNING"}

    @app.post("/api/control/scan-inbox")
    async def api_scan_inbox() -> dict[str, Any]:
        settings = _cfg()
        queued, skipped = await enqueue_discovered_bundles(settings)
        return {"queued": queued, "skipped": skipped}

    @app.post("/api/seo/test")
    async def api_seo_test(body: SEOTestRequest) -> dict[str, Any]:
        settings = _cfg()
        seo = await generate_seo_metadata(body.note, "dashboard_preview", settings)
        return seo.model_dump()

    return app


app = create_dashboard_app()
