"""Security-hardened, local-only FastAPI backend for the dynamic dashboard."""

from __future__ import annotations

import asyncio
import re
import shutil
from pathlib import Path
from typing import Annotated, Any, Literal

from arq import create_pool
from arq.connections import RedisSettings
from fastapi import FastAPI, File, Form, HTTPException, Query, UploadFile
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field
from redis.asyncio import Redis
from sqlalchemy import desc, func, select
from sqlalchemy.orm import selectinload

from publisher.ai.seo_engine import generate_seo_metadata
from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, JobStatus, VideoJob
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.queue.worker import KILL_SWITCH_KEY
from publisher.security.sanitizer import sanitize_editor_text
from publisher.security.validator import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_VIDEO_EXTENSIONS,
    FileValidationError,
    ensure_within_directory,
    validate_incoming_file,
)
from publisher.watcher.daemon import enqueue_discovered_bundles

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
SAFE_STEM_RE = re.compile(r"[^a-zA-Z0-9_-]+")


class SEOTestRequest(BaseModel):
    note: str = Field(min_length=3, max_length=4000)


class ModeUpdateRequest(BaseModel):
    dry_run: bool
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "unlisted"


def _upsert_env_file(env_path: Path, updates: dict[str, str]) -> None:
    if not env_path.is_file():
        return
    content = env_path.read_text(encoding="utf-8")
    for key, value in updates.items():
        pattern = re.compile(rf"^{re.escape(key)}=.*$", re.MULTILINE)
        line = f"{key}={value}"
        if pattern.search(content):
            content = pattern.sub(line, content, count=1)
        else:
            content = content.rstrip() + f"\n{line}\n"
    env_path.write_text(content, encoding="utf-8")


def _count_files(directory: Path) -> int:
    if not directory.is_dir():
        return 0
    return sum(1 for p in directory.iterdir() if p.is_file() and not p.name.startswith("."))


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

    @app.get("/", response_class=HTMLResponse)
    async def index() -> str:
        return STATIC_INDEX.read_text(encoding="utf-8")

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
        except OSError:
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
        except OSError:
            db_ok = False
        finally:
            await engine.dispose()

        disk = shutil.disk_usage(Path.cwd())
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
        }

    @app.get("/api/jobs")
    async def api_jobs(
        status: str | None = Query(default=None),
        limit: int = Query(default=60, ge=1, le=200),
    ) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                stmt = (
                    select(VideoJob)
                    .options(selectinload(VideoJob.uploads))
                    .order_by(desc(VideoJob.created_at))
                    .limit(limit)
                )
                if status and status != "all":
                    try:
                        stmt = stmt.where(VideoJob.status == JobStatus(status))
                    except ValueError as exc:
                        raise HTTPException(status_code=400, detail="Invalid status filter") from exc

                jobs = (await session.execute(stmt)).scalars().all()
                items = [
                    {
                        "id": j.id,
                        "bundle_name": j.bundle_name,
                        "status": j.status.value,
                        "sha256": j.sha256_hash,
                        "sha256_short": j.sha256_hash[:12],
                        "file_size_mb": round(j.file_size_bytes / (1024 * 1024), 2),
                        "title": (j.seo_payload or {}).get("title") or j.bundle_name,
                        "playlist_key": (j.seo_payload or {}).get("playlist_key") or "-",
                        "editor_raw_text": j.editor_raw_text,
                        "seo_payload": j.seo_payload,
                        "retry_count": j.retry_count,
                        "error_message": j.error_message,
                        "created_at": j.created_at.isoformat(),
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
        finally:
            await engine.dispose()
        return {"items": items}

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

        content = await video.read()
        video_dst.write_bytes(content)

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
                    items.append(
                        {
                            "name": p.name,
                            "size_kb": round(st.st_size / 1024, 1),
                        }
                    )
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
        script = PROJECT_ROOT / "scripts" / "backup_db.sh"
        if not script.is_file():
            raise HTTPException(status_code=404, detail="backup_db.sh not found")
        proc = await asyncio.create_subprocess_exec(
            str(script),
            cwd=str(PROJECT_ROOT),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await proc.communicate()
        if proc.returncode != 0:
            raise HTTPException(
                status_code=500,
                detail=(stderr or stdout).decode("utf-8", errors="replace")[:400],
            )
        return {"ok": True, "output": stdout.decode("utf-8", errors="replace").strip()}

    @app.post("/api/settings/mode")
    async def api_update_mode(body: ModeUpdateRequest) -> dict[str, Any]:
        env_path = PROJECT_ROOT / ".env"
        _upsert_env_file(
            env_path,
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
        finally:
            await engine.dispose()
        return {"items": items}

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
