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


def _dir_size_bytes(directory: Path) -> int:
    total = 0
    if not directory.is_dir():
        return 0
    for root, _dirs, files in directory.walk():
        for fname in files:
            try:
                total += (root / fname).stat().st_size
            except OSError:
                continue
    return total


def _is_safe_local_deletable(path: Path, allowed_roots: tuple[Path, ...]) -> bool:
    """Only allow auto-deleting files strictly inside local processing/completed/thumbnails dirs.

    NEVER deletes anything from `inbox_dir` or an Office LAN SMB Common Share!
    """
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved.is_relative_to(root) for root in allowed_roots)


def compute_local_storage_usage(settings: Settings, project_root: Path | None = None) -> dict[str, float | int]:
    """Return exact local media disk usage in GB across processing, completed, and thumbnails."""
    root = project_root or Path.cwd()
    proc = settings.processing_dir if settings.processing_dir.is_absolute() else (root / settings.processing_dir)
    comp = settings.completed_dir if settings.completed_dir.is_absolute() else (root / settings.completed_dir)
    thumbs = root / "data" / "thumbnails"

    used_bytes = _dir_size_bytes(proc) + _dir_size_bytes(comp) + _dir_size_bytes(thumbs)
    used_gb = round(used_bytes / (1024**3), 3)
    max_gb = float(settings.max_local_storage_gb)
    pct = round(min(100.0, (used_gb / max(0.1, max_gb)) * 100.0), 1)
    return {
        "used_gb": used_gb,
        "max_gb": max_gb,
        "used_pct": pct,
        "auto_delete_enabled": settings.enable_local_auto_delete,
        "retention_hours": float(settings.local_retention_hours),
    }


def _collect_job_local_files(job: VideoJob, allowed_roots: tuple[Path, ...]) -> list[Path]:
    """Return all safe local media & derived files belonging to a job."""
    candidates: list[Path] = []
    for path_str in (
        job.video_path,
        job.metadata_path,
        job.thumbnail_path,
        job.shorts_path,
        job.srt_path,
    ):
        if not path_str:
            continue
        p = Path(path_str)
        if p.is_file() and _is_safe_local_deletable(p, allowed_roots):
            candidates.append(p)
        # Also sweep any sibling derived artifacts (.en.srt, .auto.jpg, .norm.mp4, .opt.mp4)
        for ext in (".en.srt", ".auto.jpg", ".norm.mp4", ".opt.mp4", ".short.mp4"):
            sib = p.with_suffix(ext)
            if sib.is_file() and _is_safe_local_deletable(sib, allowed_roots):
                candidates.append(sib)
    # Deduplicate preserving order
    unique: list[Path] = []
    seen: set[Path] = set()
    for c in candidates:
        rc = c.resolve()
        if rc not in seen:
            seen.add(rc)
            unique.append(c)
    return unique


async def cleanup_completed_videos(
    session: AsyncSession,
    *,
    older_than_hours: float = 24.0,
    dry_run: bool = False,
    allowed_roots: tuple[Path, ...] | None = None,
) -> dict[str, int | float]:
    """Delete ONLY safe local media files for COMPLETED jobs older than `older_than_hours`."""
    cutoff = datetime.now(UTC) - timedelta(hours=older_than_hours)
    jobs = (
        await session.execute(
            select(VideoJob)
            .where(
                VideoJob.status == JobStatus.COMPLETED,
                VideoJob.updated_at <= cutoff,
            )
            .order_by(VideoJob.updated_at.asc())
        )
    ).scalars().all()

    deleted_files = 0
    freed_bytes = 0

    for job in jobs:
        if allowed_roots is not None:
            targets = _collect_job_local_files(job, allowed_roots)
        else:
            targets = [
                Path(p)
                for p in (job.video_path, job.metadata_path, job.thumbnail_path, job.shorts_path, job.srt_path)
                if p and Path(p).is_file()
            ]
        for p in targets:
            try:
                size = p.stat().st_size
                if not dry_run:
                    p.unlink(missing_ok=True)
                deleted_files += 1
                freed_bytes += size
            except OSError:
                continue

    freed_mb = round(freed_bytes / (1024 * 1024), 2)
    if deleted_files and not dry_run:
        session.add(
            AuditLog(
                event_type="storage_auto_cleanup",
                actor="maintenance",
                message=f"Deleted {deleted_files} completed local media file(s), freed {freed_mb} MB",
            )
        )
    logger.info(
        "cleanup_completed",
        deleted_files=deleted_files,
        freed_mb=freed_mb,
        dry_run=dry_run,
    )
    return {"deleted_files": deleted_files, "freed_mb": freed_mb}


async def enforce_local_storage_budget(
    session: AsyncSession,
    settings: Settings,
    *,
    project_root: Path | None = None,
    force: bool = False,
) -> dict[str, int | float | bool]:
    """Enforce user-configured local auto-delete retention hours AND max GB storage cap (FIFO).

    Safe for Office LAN Common Share (`direct` & `copy` modes): NEVER deletes any file outside
    local `processing_dir`, `completed_dir`, or `data/thumbnails`.
    """
    if not force and not settings.enable_local_auto_delete:
        return {"skipped": True, "deleted_files": 0, "freed_mb": 0.0}

    root = project_root or Path.cwd()
    proc = (settings.processing_dir if settings.processing_dir.is_absolute() else (root / settings.processing_dir)).resolve()
    comp = (settings.completed_dir if settings.completed_dir.is_absolute() else (root / settings.completed_dir)).resolve()
    thumbs = (root / "data" / "thumbnails").resolve()
    allowed_roots = (proc, comp, thumbs)

    # Pass 1: Delete completed local files older than user's `local_retention_hours`
    res1 = await cleanup_completed_videos(
        session,
        older_than_hours=settings.local_retention_hours,
        dry_run=False,
        allowed_roots=allowed_roots,
    )
    deleted_files = int(res1["deleted_files"])
    freed_bytes = int(float(res1["freed_mb"]) * 1024 * 1024)

    # Pass 2: If local storage STILL exceeds user's `max_local_storage_gb`, purge oldest COMPLETED jobs FIFO
    max_bytes = int(settings.max_local_storage_gb * (1024**3))
    target_bytes = int(max_bytes * 0.85)
    current_bytes = _dir_size_bytes(proc) + _dir_size_bytes(comp) + _dir_size_bytes(thumbs)

    if current_bytes > max_bytes:
        completed_jobs = (
            await session.execute(
                select(VideoJob)
                .where(VideoJob.status == JobStatus.COMPLETED)
                .order_by(VideoJob.updated_at.asc())
            )
        ).scalars().all()
        for job in completed_jobs:
            if current_bytes <= target_bytes:
                break
            for fpath in _collect_job_local_files(job, allowed_roots):
                try:
                    sz = fpath.stat().st_size
                    fpath.unlink(missing_ok=True)
                    deleted_files += 1
                    freed_bytes += sz
                    current_bytes = max(0, current_bytes - sz)
                except OSError:
                    continue
            # Also remove per-job thumbnail snapshot folder if present
            j_thumb_dir = thumbs / job.id
            if j_thumb_dir.is_dir() and j_thumb_dir.resolve().is_relative_to(thumbs):
                sz_dir = _dir_size_bytes(j_thumb_dir)
                shutil.rmtree(j_thumb_dir, ignore_errors=True)
                current_bytes = max(0, current_bytes - sz_dir)
                freed_bytes += sz_dir

    # Pass 3: Prune AuditLog entries older than 90 days to prevent unbounded DB growth
    from sqlalchemy import delete as sql_delete

    audit_cutoff = datetime.now(UTC) - timedelta(days=90)
    await session.execute(sql_delete(AuditLog).where(AuditLog.created_at < audit_cutoff))

    freed_mb = round(freed_bytes / (1024 * 1024), 2)
    return {
        "skipped": False,
        "deleted_files": deleted_files,
        "freed_mb": freed_mb,
        "used_gb_after": round(current_bytes / (1024**3), 3),
        "max_local_storage_gb": float(settings.max_local_storage_gb),
    }
