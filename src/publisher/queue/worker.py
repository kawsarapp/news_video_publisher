"""High-throughput ARQ worker backed by Redis 7 and PostgreSQL 16."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import structlog
from arq.connections import RedisSettings
from sqlalchemy import select

from publisher.ai.seo_engine import generate_seo_metadata
from publisher.config import Settings, get_settings
from publisher.dashboard.analytics import set_job_progress
from publisher.db.models import (
    AuditLog,
    JobStatus,
    Platform,
    PlatformUpload,
    UploadStatus,
    VideoJob,
)
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.notifications.telegram import send_telegram_alert
from publisher.uploaders.base import BaseUploader, DryRunUploader
from publisher.uploaders.facebook import FacebookUploader
from publisher.uploaders.youtube import YouTubeUploader

logger = structlog.get_logger(__name__)

KILL_SWITCH_KEY = "nvp:system:paused"


async def is_system_paused(redis: Any) -> bool:
    """Return True if the emergency kill switch is active in Redis."""
    value = await redis.get(KILL_SWITCH_KEY)
    return value in (b"1", "1", True)


def build_active_uploaders(settings: Settings) -> list[BaseUploader]:
    """Return configured live uploaders when DRY_RUN=false, else safe DryRunUploaders."""
    if settings.dry_run:
        return [DryRunUploader(Platform.YOUTUBE), DryRunUploader(Platform.FACEBOOK)]

    uploaders: list[BaseUploader] = []
    if settings.youtube_client_secret_path and settings.youtube_token_path:
        secret_p = Path(settings.youtube_client_secret_path)
        token_p = Path(settings.youtube_token_path)
        if secret_p.is_file() and token_p.is_file():
            uploaders.append(
                YouTubeUploader(
                    client_secret_path=secret_p,
                    token_path=token_p,
                    privacy_status=settings.youtube_privacy_status,
                )
            )
    if settings.facebook_page_id and settings.facebook_page_access_token:
        uploaders.append(
            FacebookUploader(
                page_id=settings.facebook_page_id,
                page_access_token=settings.facebook_page_access_token,
            )
        )
    return uploaders or [DryRunUploader(Platform.YOUTUBE)]


async def process_video_job(ctx: dict[str, Any], job_id: str) -> str:
    """Generate SEO metadata and dispatch parallel platform uploads for a job."""
    redis = ctx["redis"]
    if await is_system_paused(redis):
        logger.warning("kill_switch_active_job_deferred", job_id=job_id)
        return "paused"

    settings = get_settings()
    session_factory = ctx["session_factory"]

    async with session_scope(session_factory) as session:
        result = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
        job = result.scalar_one_or_none()
        if job is None:
            logger.error("job_not_found", job_id=job_id)
            return "not_found"

        job.status = JobStatus.SEO_PROCESSING
        session.add(
            AuditLog(
                event_type="job_seo_started",
                job_id=job.id,
                message=f"Starting SEO generation for {job.bundle_name}",
            )
        )

    await set_job_progress(redis, job_id, percent=20, stage="Generating AI SEO")
    seo = await generate_seo_metadata(
        editor_text=job.editor_raw_text,
        fallback_title=job.bundle_name,
        settings=settings,
    )

    uploaders = build_active_uploaders(settings)
    target_platforms = [u.platform for u in uploaders]
    await set_job_progress(
        redis,
        job_id,
        percent=55,
        stage=f"Uploading to {', '.join(p.value for p in target_platforms)}",
    )

    results = await asyncio.gather(
        *[
            uploader.upload(
                video_path=Path(job.video_path),
                seo=seo,
                thumbnail_path=Path(job.thumbnail_path) if job.thumbnail_path else None,
            )
            for uploader in uploaders
        ],
        return_exceptions=True,
    )

    async with session_scope(session_factory) as session:
        result = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
        job = result.scalar_one()
        job.seo_payload = seo.model_dump()

        failures = 0
        uploaded_urls: list[str] = []
        for platform, outcome in zip(target_platforms, results, strict=True):
            if isinstance(outcome, Exception):
                failures += 1
                session.add(
                    PlatformUpload(
                        job_id=job.id,
                        platform=platform,
                        status=UploadStatus.FAILED,
                        attempts=1,
                        last_error=str(outcome),
                    )
                )
            else:
                if outcome.remote_url:
                    uploaded_urls.append(f"{platform.value}: {outcome.remote_url}")
                session.add(
                    PlatformUpload(
                        job_id=job.id,
                        platform=platform,
                        status=UploadStatus.SUCCEEDED,
                        remote_id=outcome.remote_id,
                        remote_url=outcome.remote_url,
                        attempts=1,
                    )
                )

        if failures == 0:
            job.status = JobStatus.COMPLETED
        elif failures < len(target_platforms):
            job.status = JobStatus.PARTIAL_FAILED
        else:
            job.status = JobStatus.FAILED

        session.add(
            AuditLog(
                event_type="job_finished",
                severity="INFO" if failures == 0 else "WARNING",
                job_id=job.id,
                message=f"Job finished with status={job.status.value}",
                details={"failures": failures, "dry_run": settings.dry_run},
            )
        )

    if settings.telegram_bot_token and settings.telegram_admin_chat_id:
        summary = f"[{job.status.value.upper()}] {seo.title}"
        if uploaded_urls:
            summary += "\n" + "\n".join(uploaded_urls)
        await send_telegram_alert(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_admin_chat_id,
            message=summary,
        )

    await set_job_progress(
        redis,
        job_id,
        percent=100,
        stage="Completed" if job.status == JobStatus.COMPLETED else job.status.value,
    )
    return job.status.value


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    ctx["engine"] = engine
    ctx["session_factory"] = create_session_factory(engine)
    logger.info("worker_started", environment=settings.environment, dry_run=settings.dry_run)


async def shutdown(ctx: dict[str, Any]) -> None:
    engine = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    logger.info("worker_stopped")


class WorkerSettings:
    functions = (process_video_job,)
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 10
    job_timeout = 1800
