"""Analytics queries and live Redis progress helpers for the dashboard."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.db.models import JobStatus, Platform, PlatformUpload, UploadStatus, VideoJob

PROGRESS_PREFIX = "nvp:progress:"


async def set_job_progress(
    redis: Any,
    job_id: str,
    *,
    percent: int,
    stage: str,
) -> None:
    """Publish live job progress (0-100) to Redis with 1-hour TTL."""
    payload = json.dumps({"percent": max(0, min(100, percent)), "stage": stage})
    await redis.set(f"{PROGRESS_PREFIX}{job_id}", payload, ex=3600)


async def get_jobs_progress(redis_url: str, job_ids: list[str]) -> dict[str, dict[str, Any]]:
    """Fetch live progress payloads for a batch of job IDs from Redis."""
    if not job_ids:
        return {}
    result: dict[str, dict[str, Any]] = {}
    try:
        redis = Redis.from_url(redis_url, socket_connect_timeout=2)
        try:
            keys = [f"{PROGRESS_PREFIX}{jid}" for jid in job_ids]
            values = await redis.mget(keys)
            for jid, raw in zip(job_ids, values, strict=True):
                if raw:
                    text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                    result[jid] = json.loads(text)
        finally:
            await redis.aclose()
    except (OSError, json.JSONDecodeError, ValueError):
        return {}
    return result


def mask_secret(value: str) -> str:
    """Return a safe masked preview (never leaks full API keys)."""
    cleaned = value.strip()
    if not cleaned:
        return ""
    if len(cleaned) <= 8:
        return "••••"
    return f"{cleaned[:4]}••••{cleaned[-4:]}"


async def compute_analytics(session: AsyncSession) -> dict[str, Any]:
    """Compute 7-day volume, platform success rates, quota usage, and playlist stats."""
    now = datetime.now(UTC)
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week_start = today_start - timedelta(days=6)

    # Fetch jobs from last 7 days for daily histogram
    recent_jobs = (
        await session.execute(select(VideoJob).where(VideoJob.created_at >= week_start))
    ).scalars().all()

    daily_map: dict[str, dict[str, int]] = {}
    for offset in range(7):
        day = (week_start + timedelta(days=offset)).strftime("%Y-%m-%d")
        daily_map[day] = {"total": 0, "completed": 0, "failed": 0}

    playlist_counts: dict[str, int] = {}
    total_bytes_7d = 0
    for job in recent_jobs:
        day_key = job.created_at.astimezone(UTC).strftime("%Y-%m-%d")
        if day_key in daily_map:
            daily_map[day_key]["total"] += 1
            if job.status == JobStatus.COMPLETED:
                daily_map[day_key]["completed"] += 1
            elif job.status in {JobStatus.FAILED, JobStatus.PARTIAL_FAILED, JobStatus.QUARANTINED}:
                daily_map[day_key]["failed"] += 1
        total_bytes_7d += job.file_size_bytes
        pl_key = (job.seo_payload or {}).get("playlist_key") or "unassigned"
        playlist_counts[pl_key] = playlist_counts.get(pl_key, 0) + 1

    # Platform breakdown (all time)
    plat_rows = (
        await session.execute(
            select(
                PlatformUpload.platform,
                PlatformUpload.status,
                func.count(PlatformUpload.id),
            ).group_by(PlatformUpload.platform, PlatformUpload.status)
        )
    ).all()

    platforms: dict[str, dict[str, int]] = {}
    for plat, st, cnt in plat_rows:
        bucket = platforms.setdefault(plat.value, {"succeeded": 0, "failed": 0, "total": 0})
        bucket["total"] += int(cnt)
        if st == UploadStatus.SUCCEEDED:
            bucket["succeeded"] += int(cnt)
        elif st == UploadStatus.FAILED:
            bucket["failed"] += int(cnt)

    # Today's YouTube uploads (for quota meter)
    yt_today = (
        await session.execute(
            select(func.count(PlatformUpload.id)).where(
                PlatformUpload.platform == Platform.YOUTUBE,
                PlatformUpload.status == UploadStatus.SUCCEEDED,
                PlatformUpload.created_at >= today_start,
            )
        )
    ).scalar_one()

    total_all = (await session.execute(select(func.count(VideoJob.id)))).scalar_one()
    completed_all = (
        await session.execute(
            select(func.count(VideoJob.id)).where(VideoJob.status == JobStatus.COMPLETED)
        )
    ).scalar_one()
    success_rate = round((completed_all / total_all) * 100, 1) if total_all else 100.0

    return {
        "daily": [{"date": d, **vals} for d, vals in daily_map.items()],
        "platforms": platforms,
        "playlists": [
            {"key": k, "count": v}
            for k, v in sorted(playlist_counts.items(), key=lambda x: -x[1])
        ],
        "total_mb_7d": round(total_bytes_7d / (1024 * 1024), 2),
        "success_rate_pct": success_rate,
        "youtube_uploads_today": int(yt_today),
        "youtube_estimated_units_today": int(yt_today) * 1600,
    }
