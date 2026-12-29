"""Editor Performance Leaderboard & Daily Newsroom Summary Reports (#12)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from publisher.db.models import JobStatus, VideoJob


def detect_editor_key(job: VideoJob) -> str:
    """Derive editor/desk identifier from route_tag subfolder or filename prefix."""
    tag = (job.route_tag or "all").strip().lower()
    if tag and tag not in {"all", "breaking"}:
        return tag
    # Optional filename prefix convention: editor_rahim__news_title
    if "__" in job.bundle_name:
        prefix = job.bundle_name.split("__", 1)[0].strip().lower()
        if prefix:
            return prefix
    return "general_desk"


async def compute_editor_performance(
    session: AsyncSession,
    *,
    days: int = 7,
) -> dict[str, Any]:
    """Compute per-editor/desk video volume, success rate, rejections, and views."""
    since = datetime.now(UTC) - timedelta(days=max(1, days))
    stmt = (
        select(VideoJob)
        .options(selectinload(VideoJob.uploads))
        .where(VideoJob.created_at >= since)
    )
    jobs = (await session.execute(stmt)).scalars().all()

    buckets: dict[str, dict[str, Any]] = {}
    totals = {"total": 0, "completed": 0, "failed": 0, "breaking": 0, "views": 0, "mb": 0.0}

    for job in jobs:
        key = detect_editor_key(job)
        rec = buckets.setdefault(
            key,
            {
                "editor": key,
                "total": 0,
                "completed": 0,
                "failed": 0,
                "breaking": 0,
                "total_mb": 0.0,
                "total_views": 0,
            },
        )
        size_mb = job.file_size_bytes / (1024 * 1024)
        views = sum(int(u.views_count or 0) for u in job.uploads)
        rec["total"] += 1
        rec["total_mb"] += size_mb
        rec["total_views"] += views
        totals["total"] += 1
        totals["mb"] += size_mb
        totals["views"] += views

        if job.status == JobStatus.COMPLETED:
            rec["completed"] += 1
            totals["completed"] += 1
        elif job.status in {JobStatus.FAILED, JobStatus.PARTIAL_FAILED, JobStatus.QUARANTINED, JobStatus.DLQ}:
            rec["failed"] += 1
            totals["failed"] += 1

        if job.priority >= 10:
            rec["breaking"] += 1
            totals["breaking"] += 1

    leaderboard: list[dict[str, Any]] = []
    for rec in buckets.values():
        total = max(1, int(rec["total"]))
        leaderboard.append(
            {
                **rec,
                "total_mb": round(float(rec["total_mb"]), 1),
                "success_rate_pct": round((int(rec["completed"]) / total) * 100.0, 1),
            }
        )
    leaderboard.sort(key=lambda r: (-int(r["completed"]), -int(r["total_views"]), str(r["editor"])))

    return {
        "days": days,
        "generated_at": datetime.now(UTC).isoformat(),
        "totals": {**totals, "mb": round(float(totals["mb"]), 1)},
        "editors": leaderboard,
    }


def build_daily_telegram_report(report: dict[str, Any]) -> str:
    """Render a concise Bangla + English summary message for Admin Telegram."""
    t = report["totals"]
    lines = [
        f"📊 Daily Newsroom Report (Last {report['days']}d)",
        f"• Total Videos: {t['total']} (Completed: {t['completed']}, Failed/Rejected: {t['failed']})",
        f"• Breaking News: {t['breaking']} | Volume: {t['mb']} MB | Views: {t['views']}",
    ]
    editors = report.get("editors") or []
    if editors:
        lines.append("\n🏆 Top Editors / Desks:")
        for idx, ed in enumerate(editors[:5], start=1):
            lines.append(
                f"{idx}. {ed['editor']}: {ed['completed']}/{ed['total']} OK "
                f"({ed['success_rate_pct']}%) • {ed['total_views']} views"
            )
    return "\n".join(lines)


def build_editor_report_csv(report: dict[str, Any]) -> bytes:
    """Export Editor Leaderboard as UTF-8 BOM CSV (renders Bangla cleanly in Windows Excel)."""
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "Editor / Desk",
            "Total Videos",
            "Completed",
            "Failed / Rejected",
            "Success Rate (%)",
            "Breaking News",
            "Total Volume (MB)",
            "Total Views",
        ]
    )
    for ed in report.get("editors") or []:
        writer.writerow(
            [
                ed["editor"],
                ed["total"],
                ed["completed"],
                ed["failed"],
                ed["success_rate_pct"],
                ed["breaking"],
                ed["total_mb"],
                ed["total_views"],
            ]
        )
    return ("\ufeff" + buf.getvalue()).encode("utf-8")
