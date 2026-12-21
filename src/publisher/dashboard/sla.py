"""Editor Productivity & Turnaround SLA Report (export -> live duration)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.db.models import JobStatus, VideoJob


async def compute_editor_sla_report(
    session: AsyncSession,
    *,
    days: int = 7,
) -> dict[str, Any]:
    """Compute per-editor video counts, completion rates, and average turnaround seconds."""
    cutoff = datetime.now(UTC) - timedelta(days=days)
    jobs = (
        await session.execute(select(VideoJob).where(VideoJob.created_at >= cutoff))
    ).scalars().all()

    by_editor: dict[str, dict[str, Any]] = {}
    all_turnarounds: list[float] = []

    for job in jobs:
        editor = (job.editor_name or "default_editor").strip() or "default_editor"
        bucket = by_editor.setdefault(
            editor,
            {
                "editor": editor,
                "total": 0,
                "completed": 0,
                "failed": 0,
                "pending_approval": 0,
                "turnarounds": [],
            },
        )
        bucket["total"] += 1
        if job.status == JobStatus.COMPLETED:
            bucket["completed"] += 1
            delta = (job.updated_at - job.created_at).total_seconds()
            if delta >= 0:
                bucket["turnarounds"].append(delta)
                all_turnarounds.append(delta)
        elif job.status == JobStatus.PENDING_APPROVAL:
            bucket["pending_approval"] += 1
        elif job.status in {JobStatus.FAILED, JobStatus.PARTIAL_FAILED, JobStatus.QUARANTINED}:
            bucket["failed"] += 1

    editors_summary = []
    for entry in by_editor.values():
        times = entry.pop("turnarounds")
        entry["avg_turnaround_sec"] = round(sum(times) / len(times), 1) if times else 0.0
        editors_summary.append(entry)

    editors_summary.sort(key=lambda e: -e["total"])
    overall_avg = round(sum(all_turnarounds) / len(all_turnarounds), 1) if all_turnarounds else 0.0

    return {
        "days": days,
        "overall_avg_turnaround_sec": overall_avg,
        "total_jobs": len(jobs),
        "editors": editors_summary,
    }
