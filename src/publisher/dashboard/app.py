"""Security-hardened, local-only FastAPI backend for the dynamic dashboard."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException, Query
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
from publisher.watcher.daemon import enqueue_discovered_bundles

STATIC_INDEX = Path(__file__).parent / "static" / "index.html"


class SEOTestRequest(BaseModel):
    note: str = Field(min_length=3, max_length=4000)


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

        inbox_count = 0
        if settings.inbox_dir.is_dir():
            inbox_count = sum(
                1 for p in settings.inbox_dir.iterdir() if p.is_file() and not p.name.startswith(".")
            )

        return {
            "environment": settings.environment,
            "dry_run": settings.dry_run,
            "ai_provider": settings.ai_provider,
            "ai_model": settings.ai_model,
            "youtube_privacy": settings.youtube_privacy_status,
            "redis_state": redis_state,
            "paused": paused,
            "db_ok": db_ok,
            "inbox_files": inbox_count,
            "connections": _connection_badges(settings),
            "counts": counts,
            "total_jobs": sum(counts.values()),
        }

    @app.get("/api/jobs")
    async def api_jobs(
        status: str | None = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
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
                        "sha256_short": j.sha256_hash[:12],
                        "file_size_mb": round(j.file_size_bytes / (1024 * 1024), 2),
                        "title": (j.seo_payload or {}).get("title") or j.bundle_name,
                        "playlist_key": (j.seo_payload or {}).get("playlist_key") or "-",
                        "error_message": j.error_message,
                        "created_at": j.created_at.isoformat(),
                        "uploads": [
                            {
                                "platform": u.platform.value,
                                "status": u.status.value,
                                "remote_url": u.remote_url,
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
