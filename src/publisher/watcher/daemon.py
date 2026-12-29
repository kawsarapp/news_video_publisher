"""Continuous inbox watcher daemon that validates bundles and enqueues to Redis/ARQ."""

from __future__ import annotations

import asyncio
import re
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
from publisher.network_share import SeenFilesCache, fast_copy_file
from publisher.security.sanitizer import sanitize_editor_text
from publisher.watcher.inbox import HIGH_PRIORITY_PREFIXES, ExportBundle, discover_ready_bundles
from publisher.win_compat import fast_move_file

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


def _ingest_bundle_to_processing(
    bundle: ExportBundle,
    processing_dir: Path,
    *,
    ingest_mode: str = "move",
) -> tuple[Path, Path | None, Path | None]:
    """Ingest a validated bundle according to mode: `move`, `copy` (LAN Share), or `direct`."""
    if ingest_mode == "direct":
        return (
            bundle.video.path,
            bundle.metadata_file.path if bundle.metadata_file else None,
            bundle.thumbnail_file.path if bundle.thumbnail_file else None,
        )

    processing_dir.mkdir(parents=True, exist_ok=True)
    transfer = fast_copy_file if ingest_mode == "copy" else fast_move_file
    # Prefix with short SHA-256 hash so same-named videos from different folders never overwrite each other
    unique_prefix = f"{bundle.video.sha256[:8]}_" if bundle.video.sha256 else ""

    video_dst = processing_dir / f"{unique_prefix}{bundle.video.path.name}"
    transfer(bundle.video.path, video_dst)

    meta_dst: Path | None = None
    if bundle.metadata_file is not None and bundle.metadata_file.path.exists():
        meta_dst = processing_dir / f"{unique_prefix}{bundle.metadata_file.path.name}"
        transfer(bundle.metadata_file.path, meta_dst)

    thumb_dst: Path | None = None
    if bundle.thumbnail_file is not None and bundle.thumbnail_file.path.exists():
        thumb_dst = processing_dir / f"{unique_prefix}{bundle.thumbnail_file.path.name}"
        transfer(bundle.thumbnail_file.path, thumb_dst)

    return video_dst, meta_dst, thumb_dst


def _move_bundle_to_processing(bundle: ExportBundle, processing_dir: Path) -> tuple[Path, Path | None, Path | None]:
    """Move validated bundle files out of inbox so they are never double-scanned."""
    return _ingest_bundle_to_processing(bundle, processing_dir, ingest_mode="move")


async def enqueue_discovered_bundles(settings: Settings) -> tuple[int, int]:
    """Scan inbox once, ingest valid bundles (move/copy/direct), save to Postgres, enqueue to Redis."""
    seen_cache = (
        SeenFilesCache(settings.log_dir / "seen_inbox_files.json")
        if settings.inbox_ingest_mode in {"copy", "direct"}
        else None
    )
    bundles = discover_ready_bundles(settings, seen_cache=seen_cache)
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
                    if seen_cache is not None:
                        seen_cache.mark_seen(bundle.video.path)
                    logger.info(
                        "duplicate_bundle_skipped",
                        bundle=bundle.stem,
                        sha256=bundle.video.sha256[:12],
                    )
                    continue

                video_dst, meta_dst, thumb_dst = _ingest_bundle_to_processing(
                    bundle,
                    settings.processing_dir,
                    ingest_mode=settings.inbox_ingest_mode,
                )
                if seen_cache is not None:
                    seen_cache.mark_seen(bundle.video.path)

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


async def run_watch_loop(settings: Settings, *, poll_interval_seconds: float = 30.0) -> None:
    """Continuously poll inbox directory until interrupted (dynamically reloads INBOX_DIR)."""
    settings.ensure_directories()
    heartbeat_ttl = max(90, int(poll_interval_seconds * 3))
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
                await r.set("nvp:heartbeat:watcher", datetime.now(UTC).isoformat(), ex=heartbeat_ttl)
                await r.aclose()
            except (OSError, RedisError):
                pass
            queued, skipped = await enqueue_discovered_bundles(current)
            if queued or skipped:
                logger.info("watch_cycle_complete", queued=queued, skipped=skipped)
        except (OSError, RuntimeError, ValueError, RedisError, SQLAlchemyError) as exc:
            logger.error("watch_cycle_error", error=str(exc))
        await asyncio.sleep(poll_interval_seconds)
