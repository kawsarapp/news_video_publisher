"""Smart Drip Scheduler — prevents spam flags & spaces uploads for peak reach."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta


def compute_next_publish_time(
    *,
    last_scheduled_at: datetime | None,
    drip_interval_minutes: int = 10,
    priority: int = 0,
    now: datetime | None = None,
) -> datetime | None:
    """Return UTC publish timestamp for drip spacing, or None for immediate upload.

    - Breaking news (`priority >= 10`) or `drip_interval_minutes <= 0` publishes immediately.
    - Regular news is spaced at least `drip_interval_minutes` after `last_scheduled_at`.
    """
    if priority >= 10 or drip_interval_minutes <= 0:
        return None

    current = now or datetime.now(UTC)
    if last_scheduled_at is None:
        return None

    last_utc = (
        last_scheduled_at.replace(tzinfo=UTC)
        if last_scheduled_at.tzinfo is None
        else last_scheduled_at.astimezone(UTC)
    )
    next_slot = last_utc + timedelta(minutes=drip_interval_minutes)
    if next_slot <= current:
        return None
    return next_slot
