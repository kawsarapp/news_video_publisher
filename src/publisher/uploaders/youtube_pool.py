"""YouTube Daily Quota Auto-Pool & Multi-Project Failover (#1).

Allows newsrooms uploading 500-700+ videos/day to pool multiple Google Cloud OAuth
projects and automatically rotate when a project approaches its daily quota limit
or receives HTTP 403 `quotaExceeded`.
"""

from __future__ import annotations

import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.db.models import AuditLog, YouTubeQuotaProject

logger = structlog.get_logger(__name__)

UPLOAD_COST_UNITS = 1600
SAFE_POOL_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def today_utc_str() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def save_pool_secret_file(secrets_dir: Path, project_name: str, payload: dict[str, Any]) -> Path:
    """Validate and save a Google OAuth client_secret JSON into secrets/youtube_pool/."""
    creds = payload.get("installed") or payload.get("web") or payload
    if not isinstance(creds, dict) or not creds.get("client_id") or not creds.get("client_secret"):
        raise ValueError("Invalid Google OAuth JSON: missing client_id or client_secret.")

    pool_dir = secrets_dir / "youtube_pool"
    pool_dir.mkdir(parents=True, exist_ok=True)
    safe_name = SAFE_POOL_NAME_RE.sub("_", project_name.strip()).strip("_") or "yt_project"
    target = pool_dir / f"{safe_name}.json"
    target.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    if os.name != "nt":
        os.chmod(target, 0o600)
    return target


def choose_next_available_project(
    projects: list[YouTubeQuotaProject],
    *,
    cost_units: int = UPLOAD_COST_UNITS,
    today: str | None = None,
) -> YouTubeQuotaProject | None:
    """Select the healthiest active YouTube OAuth project with enough daily quota remaining."""
    day = today or today_utc_str()
    candidates: list[tuple[int, YouTubeQuotaProject]] = []
    for proj in projects:
        if not proj.is_active:
            continue
        if not Path(proj.secret_path).is_file():
            continue
        used = proj.used_units_today if proj.quota_date == day else 0
        remaining = proj.daily_limit_units - used
        if remaining >= cost_units:
            candidates.append((used, proj))
    if not candidates:
        return None
    # Least-used project first to spread daily quota evenly
    candidates.sort(key=lambda item: item[0])
    return candidates[0][1]


async def acquire_quota_project(
    session: AsyncSession,
    *,
    cost_units: int = UPLOAD_COST_UNITS,
) -> YouTubeQuotaProject | None:
    """Fetch active pool projects, reset stale day counters, and return best available."""
    day = today_utc_str()
    rows = list((await session.execute(select(YouTubeQuotaProject))).scalars().all())
    for proj in rows:
        if proj.quota_date != day:
            proj.quota_date = day
            proj.used_units_today = 0
            proj.last_error = None
    return choose_next_available_project(rows, cost_units=cost_units, today=day)


async def record_project_quota_usage(
    session: AsyncSession,
    project_id: str,
    *,
    units: int = UPLOAD_COST_UNITS,
    exhausted: bool = False,
    error_message: str = "",
) -> None:
    """Increment daily quota usage or mark a project exhausted on HTTP 403 quotaExceeded."""
    day = today_utc_str()
    proj = (
        await session.execute(
            select(YouTubeQuotaProject).where(YouTubeQuotaProject.id == project_id)
        )
    ).scalar_one_or_none()
    if proj is None:
        return
    if proj.quota_date != day:
        proj.quota_date = day
        proj.used_units_today = 0

    if exhausted:
        proj.used_units_today = proj.daily_limit_units
        proj.last_error = error_message[:300] or "quotaExceeded"
        session.add(
            AuditLog(
                event_type="youtube_quota_pool_exhausted",
                severity="WARNING",
                actor="worker",
                message=f"YouTube OAuth project '{proj.name}' reached daily quota; rotating to next project.",
            )
        )
    else:
        proj.used_units_today += max(0, units)
        proj.last_error = None


def is_quota_exceeded_error(exc: Exception) -> bool:
    """Detect YouTube Data API v3 HTTP 403 quotaExceeded errors."""
    msg = str(exc).lower()
    return "quotaexceeded" in msg or "daily limit exceeded" in msg or "quota" in msg and "403" in msg
