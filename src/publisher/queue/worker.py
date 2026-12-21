"""High-throughput ARQ worker backed by Redis 7 and PostgreSQL 16."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import structlog
from arq.connections import RedisSettings
from sqlalchemy import select

from publisher.ai.seo_engine import generate_seo_metadata
from publisher.config import get_settings
from publisher.db.models import (
    AuditLog,
    JobStatus,
    Platform,
    PlatformUpload,
    UploadStatus,
    VideoJob,
)
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.uploaders.base import DryRunUploader

logger = structlog.get_logger(__name__)

KILL_SWITCH_KEY = "nvp:system:paused"


async def is_system_paused(redis: Any) -> bool:
    """Return True if the emergency kill switch is active in Redis."""
    value = await redis.get(KILL_SWITCH_KEY)
    return value in (b"1", "1", True)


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

    seo = await generate_seo_metadata(
        editor_text=job.editor_raw_text,
        fallback_title=job.bundle_name,
        settings=settings,
    )

    target_platforms = [Platform.YOUTUBE, Platform.FACEBOOK]
    uploaders = [DryRunUploader(p) for p in target_platforms]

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
