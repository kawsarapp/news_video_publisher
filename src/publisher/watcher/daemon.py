"""Continuous inbox watcher daemon that validates bundles and enqueues to Redis/ARQ."""

from __future__ import annotations

import asyncio
import re
import shutil
import time
from datetime import UTC, datetime
from pathlib import Path

import structlog
from arq import create_pool
from arq.connections import RedisSettings
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, JobStatus, VideoJob
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.security.sanitizer import sanitize_editor_text
from publisher.watcher.inbox import HIGH_PRIORITY_PREFIXES, ExportBundle, discover_ready_bundles

logger = structlog.get_logger(__name__)


def extract_title_from_filename(stem: str) -> str:
    """Turn an editor's exported filename into a clean news title if no .txt sidecar exists."""
    cleaned = stem.strip()
    lower = cleaned.lower()
    for prefix in HIGH_PRIORITY_PREFIXES:
        if lower.startswith(prefix):
            cleaned = cleaned[len(prefix) :]
            break
    cleaned = re.sub(r"[_\-]+", " ", cleaned)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return sanitize_editor_text(cleaned)


def _safe_move_file(src: Path, dst: Path, *, retries: int = 5, delay_seconds: float = 0.6) -> None:
    """Move a file with Windows [WinError 32] file-lock retry protection."""
    last_exc: OSError | None = None
    for attempt in range(retries):
        try:
            shutil.move(str(src), str(dst))
            return
        except PermissionError as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(delay_seconds)
    if last_exc is not None:
        raise last_exc


def _move_bundle_to_processing(bundle: ExportBundle, processing_dir: Path) -> tuple[Path, Path | None, Path | None]:
    """Move validated bundle files out of inbox so they are never double-scanned."""
    processing_dir.mkdir(parents=True, exist_ok=True)

    video_dst = processing_dir / bundle.video.path.name
    _safe_move_file(bundle.video.path, video_dst)

    meta_dst: Path | None = None
    if bundle.metadata_file is not None and bundle.metadata_file.path.exists():
        meta_dst = processing_dir / bundle.metadata_file.path.name
        _safe_move_file(bundle.metadata_file.path, meta_dst)

    thumb_dst: Path | None = None
    if bundle.thumbnail_file is not None and bundle.thumbnail_file.path.exists():
        thumb_dst = processing_dir / bundle.thumbnail_file.path.name
        _safe_move_file(bundle.thumbnail_file.path, thumb_dst)

    return video_dst, meta_dst, thumb_dst


async def enqueue_discovered_bundles(settings: Settings) -> tuple[int, int]:
    """Scan inbox once, move valid bundles to processing/, save to Postgres, enqueue to Redis."""
    bundles = discover_ready_bundles(settings)
    if not bundles:
        return 0, 0

    engine = create_engine(settings.database_url)
    session_factory = create_session_factory(engine)
    redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
    queued = 0
    skipped = 0
    try:
        for bundle in bundles:
            raw_text = ""
            if bundle.metadata_file is not None:
                raw_text = sanitize_editor_text(
                    bundle.metadata_file.path.read_text(encoding="utf-8", errors="replace")
                )
            if not raw_text:
                raw_text = extract_title_from_filename(bundle.stem)

            async with session_scope(session_factory) as session:
                existing = await session.execute(
                    select(VideoJob.id).where(VideoJob.sha256_hash == bundle.video.sha256)
                )
                if existing.scalar_one_or_none() is not None:
                    skipped += 1
                    logger.info(
                        "duplicate_bundle_skipped",
                        bundle=bundle.stem,
                        sha256=bundle.video.sha256[:12],
                    )
                    continue

                video_dst, meta_dst, thumb_dst = _move_bundle_to_processing(
                    bundle, settings.processing_dir
                )

                job = VideoJob(
                    bundle_name=bundle.stem,
                    video_path=str(video_dst),
                    metadata_path=str(meta_dst) if meta_dst else None,
                    thumbnail_path=str(thumb_dst) if thumb_dst else None,
                    sha256_hash=bundle.video.sha256,
                    file_size_bytes=bundle.video.size_bytes,
                    editor_raw_text=raw_text,
                    priority=bundle.priority,
                    route_tag=bundle.route_tag,
                    status=JobStatus.PENDING,
                )
                session.add(job)
                await session.flush()
                job_id = job.id
                session.add(
                    AuditLog(
                        event_type="job_enqueued",
                        job_id=job_id,
                        message=f"Enqueued bundle {bundle.stem}",
                    )
                )

            await redis_pool.enqueue_job("process_video_job", job_id)
            queued += 1
            logger.info("bundle_enqueued", job_id=job_id, bundle=bundle.stem)
    finally:
        await redis_pool.close()
        await engine.dispose()

    return queued, skipped


async def run_watch_loop(settings: Settings, *, poll_interval_seconds: float = 3.0) -> None:
    """Continuously poll inbox directory until interrupted (dynamically reloads INBOX_DIR)."""
    settings.ensure_directories()
    logger.info(
        "inbox_watcher_started",
        inbox=str(settings.inbox_dir),
        poll_interval=poll_interval_seconds,
        dry_run=settings.dry_run,
    )
    while True:
        try:
            current = get_settings()
            try:
                r = Redis.from_url(current.redis_url, socket_connect_timeout=2)
                await r.set("nvp:heartbeat:watcher", datetime.now(UTC).isoformat(), ex=30)
                await r.aclose()
            except (OSError, RedisError):
                pass
            queued, skipped = await enqueue_discovered_bundles(current)
            if queued or skipped:
                logger.info("watch_cycle_complete", queued=queued, skipped=skipped)
        except (OSError, RuntimeError, ValueError, RedisError, SQLAlchemyError) as exc:
            logger.error("watch_cycle_error", error=str(exc))
        await asyncio.sleep(poll_interval_seconds)
