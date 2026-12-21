"""Facebook Graph API async Page video uploader."""

from __future__ import annotations

from pathlib import Path

import httpx
import structlog

from publisher.ai.schemas import SEOOutput
from publisher.db.models import Platform
from publisher.uploaders.base import BaseUploader, UploadResult

logger = structlog.get_logger(__name__)

GRAPH_API_VERSION = "v21.0"


class FacebookUploader(BaseUploader):
    """Uploads videos to a Facebook Page via Meta Graph API."""

    platform = Platform.FACEBOOK

    def __init__(
        self,
        *,
        page_id: str,
        page_access_token: str,
        timeout_seconds: float = 120.0,
    ) -> None:
        self.page_id = page_id
        self.page_access_token = page_access_token
        self.timeout_seconds = timeout_seconds

    def build_caption(self, seo: SEOOutput) -> str:
        """Combine sanitized Facebook caption with normalized hashtags."""
        hashtags = " ".join(seo.hashtags[:10])
        if hashtags and hashtags not in seo.facebook_caption:
            return f"{seo.facebook_caption}\n\n{hashtags}".strip()
        return seo.facebook_caption.strip()

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        endpoint = f"https://graph-video.facebook.com/{GRAPH_API_VERSION}/{self.page_id}/videos"
        caption = self.build_caption(seo)

        data = {
            "access_token": self.page_access_token,
            "title": seo.title[:100],
            "description": caption,
        }

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            with video_path.open("rb") as video_handle:
                files: dict[str, tuple[str, object, str]] = {
                    "source": (video_path.name, video_handle, "video/mp4")
                }
                thumb_handle = None
                if thumbnail_path and thumbnail_path.is_file():
                    thumb_handle = thumbnail_path.open("rb")
                    files["thumb"] = (thumbnail_path.name, thumb_handle, "image/jpeg")
                try:
                    resp = await client.post(endpoint, data=data, files=files)
                    resp.raise_for_status()
                finally:
                    if thumb_handle is not None:
                        thumb_handle.close()

        video_id = str(resp.json()["id"])
        url = f"https://www.facebook.com/{self.page_id}/videos/{video_id}"
        logger.info("facebook_upload_succeeded", video_id=video_id, page_id=self.page_id)
        return UploadResult(platform=self.platform, remote_id=video_id, remote_url=url)
