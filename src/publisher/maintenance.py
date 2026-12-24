"""Smart local storage auto-cleanup for completed videos (protects NVMe disk space)."""

from __future__ import annotations

import gzip
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.config import Settings
from publisher.db.models import AuditLog, JobStatus, VideoJob
from publisher.uploaders.r2 import upload_file_to_r2

logger = structlog.get_logger(__name__)


def run_cross_platform_backup(
    settings: Settings,
    project_root: Path,
    *,
    retention_days: int = 30,
) -> dict[str, str | bool]:
    """Create a compressed PostgreSQL backup & upload to R2 on Windows, Linux, and macOS."""
    backup_dir = settings.backup_dir
    if not backup_dir.is_absolute():
        backup_dir = (project_root / backup_dir).resolve()
    backup_dir.mkdir(parents=True, exist_ok=True)

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_file = backup_dir / f"nvp_db_{ts}.sql.gz"

    ddev_bin = shutil.which("ddev")
    docker_bin = shutil.which("docker")
    if ddev_bin and (project_root / ".ddev" / "config.yaml").is_file():
        proc = subprocess.run(
            [ddev_bin, "export-db", f"--file={out_file}", "--gzip"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        if proc.returncode != 0 or not out_file.is_file():
            raise RuntimeError(
                f"ddev export-db failed: {(proc.stderr or proc.stdout).strip()[:300]}"
            )
    elif docker_bin:
        proc_bytes = subprocess.run(
            [docker_bin, "exec", "nvp-postgres", "pg_dump", "-U", "db", "db"],
            capture_output=True,
            timeout=300,
            check=False,
        )
        if proc_bytes.returncode != 0 or not proc_bytes.stdout:
            err = proc_bytes.stderr.decode("utf-8", errors="replace").strip()[:300]
            raise RuntimeError(f"docker pg_dump failed: {err}")
        with gzip.open(out_file, "wb") as gz:
            gz.write(proc_bytes.stdout)
    else:
        raise RuntimeError("Neither ddev nor docker found in PATH for DB backup.")

    r2_uploaded = False
    if (
        settings.r2_account_id
        and settings.r2_backup_bucket
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
    ):
        upload_file_to_r2(
            local_path=out_file,
            object_key=f"postgres/{out_file.name}",
            bucket=settings.r2_backup_bucket,
            account_id=settings.r2_account_id,
            access_key_id=settings.r2_access_key_id,
            secret_access_key=settings.r2_secret_access_key,
            content_type="application/gzip",
        )
        r2_uploaded = True

    cutoff = datetime.now(UTC).timestamp() - (retention_days * 86400)
    for old in backup_dir.glob("nvp_db_*.sql.gz"):
        if old.is_file() and old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)

    return {"file": out_file.name, "r2_uploaded": r2_uploaded}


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
