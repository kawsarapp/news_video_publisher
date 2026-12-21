"""YouTube Analytics & Performance Metrics Sync (Views, Likes, Comments)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from publisher.config import Settings
from publisher.db.models import Platform, PlatformUpload, UploadStatus
from publisher.uploaders.youtube import YouTubeUploader

logger = structlog.get_logger(__name__)

YOUTUBE_VIDEOS_STATS_URL = "https://www.googleapis.com/youtube/v3/videos"


async def sync_youtube_performance_metrics(
    session: AsyncSession,
    settings: Settings,
    *,
    limit: int = 50,
) -> dict[str, int]:
    """Fetch live Views, Likes, and Comments for uploaded YouTube videos."""
    secret_p = Path(settings.youtube_client_secret_path or "")
    token_p = Path(settings.youtube_token_path or "")
    if not (secret_p.is_file() and token_p.is_file()):
        return {"checked": 0, "updated": 0}

    uploads = (
        await session.execute(
            select(PlatformUpload)
            .where(
                PlatformUpload.platform == Platform.YOUTUBE,
                PlatformUpload.status == UploadStatus.SUCCEEDED,
                PlatformUpload.remote_id.is_not(None),
            )
            .limit(limit)
        )
    ).scalars().all()

    real_uploads = [u for u in uploads if u.remote_id and not u.remote_id.startswith("dryrun-")]
    if not real_uploads:
        return {"checked": 0, "updated": 0}

    uploader = YouTubeUploader(client_secret_path=secret_p, token_path=token_p)
    ids = ",".join(str(u.remote_id) for u in real_uploads[:50])

    async with httpx.AsyncClient(timeout=25.0) as client:
        access_token = await uploader._get_access_token(client)
        resp = await client.get(
            YOUTUBE_VIDEOS_STATS_URL,
            params={"part": "statistics", "id": ids},
            headers={"Authorization": f"Bearer {access_token}"},
        )
        resp.raise_for_status()
        items: list[dict[str, Any]] = resp.json().get("items", [])

    stats_by_id = {str(item["id"]): item.get("statistics", {}) for item in items}
    updated = 0
    for row in real_uploads:
        st = stats_by_id.get(str(row.remote_id))
        if st:
            row.views_count = int(st.get("viewCount") or 0)
            row.likes_count = int(st.get("likeCount") or 0)
            row.comments_count = int(st.get("commentCount") or 0)
            updated += 1

    logger.info("youtube_metrics_synced", checked=len(real_uploads), updated=updated)
    return {"checked": len(real_uploads), "updated": updated}
