"""Smart local storage auto-cleanup for completed videos (protects NVMe disk space)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.db.models import AuditLog, JobStatus, VideoJob

logger = structlog.get_logger(__name__)


async def cleanup_completed_videos(
    session: AsyncSession,
    *,
    older_than_hours: float = 24.0,
    dry_run: bool = False,
) -> dict[str, int | float]:
    """Delete local media files for COMPLETED jobs older than `older_than_hours`."""
    cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
    jobs = (
        await session.execute(
            select(VideoJob).where(
                VideoJob.status == JobStatus.COMPLETED,
                VideoJob.updated_at <= cutoff,
            )
        )
    ).scalars().all()

    deleted_files = 0
    freed_bytes = 0

    for job in jobs:
        for path_str in (job.video_path, job.metadata_path, job.thumbnail_path):
            if not path_str:
                continue
            p = Path(path_str)
            if p.is_file():
                size = p.stat().st_size
                if not dry_run:
                    p.unlink(missing_ok=True)
                deleted_files += 1
                freed_bytes += size

    freed_mb = round(freed_bytes / (1024 * 1024), 2)
    if deleted_files and not dry_run:
        session.add(
            AuditLog(
                event_type="storage_auto_cleanup",
                actor="maintenance",
                message=f"Deleted {deleted_files} completed media file(s), freed {freed_mb} MB",
            )
        )
    logger.info(
        "cleanup_completed",
        deleted_files=deleted_files,
        freed_mb=freed_mb,
        dry_run=dry_run,
    )
    return {"deleted_files": deleted_files, "freed_mb": freed_mb}
