"""Facebook Graph API async 3-phase Resumable Chunked Video Uploader.

Uses Meta's official start -> transfer (chunked with network-drop retry) -> finish
protocol so 10-15 GB news videos upload with constant low RAM and zero cancellation.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import httpx
import structlog

from publisher.ai.schemas import SEOOutput
from publisher.db.models import Platform
from publisher.uploaders.base import BaseUploader, UploadResult

logger = structlog.get_logger(__name__)

GRAPH_API_VERSION = "v21.0"
MAX_CHUNK_RETRIES = 10


class FacebookUploader(BaseUploader):
    """Uploads videos to a Facebook Page via Meta Graph API resumable chunking."""

    platform = Platform.FACEBOOK

    def __init__(
        self,
        *,
        page_id: str,
        page_access_token: str,
        timeout_seconds: float = 180.0,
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
        file_size = video_path.stat().st_size

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            # Phase 1: Start resumable session
            start_resp = await client.post(
                endpoint,
                data={
                    "upload_phase": "start",
                    "file_size": str(file_size),
                    "access_token": self.page_access_token,
                },
            )
            start_resp.raise_for_status()
            start_data = start_resp.json()
            session_id = str(start_data["upload_session_id"])
            video_id = str(start_data["video_id"])
            start_offset = int(start_data["start_offset"])
            end_offset = int(start_data["end_offset"])

            # Phase 2: Chunked transfer with automatic network-drop retry
            with video_path.open("rb") as handle:
                while start_offset < end_offset:
                    handle.seek(start_offset)
                    chunk = handle.read(end_offset - start_offset)
                    attempts = 0
                    while True:
                        try:
                            tr_resp = await client.post(
                                endpoint,
                                data={
                                    "upload_phase": "transfer",
                                    "upload_session_id": session_id,
                                    "start_offset": str(start_offset),
                                    "access_token": self.page_access_token,
                                },
                                files={"video_file_chunk": (video_path.name, chunk, "video/mp4")},
                            )
                            tr_resp.raise_for_status()
                            tr_data = tr_resp.json()
                            start_offset = int(tr_data["start_offset"])
                            end_offset = int(tr_data["end_offset"])
                            break
                        except httpx.HTTPStatusError as exc:
                            # Never waste retries on permanent 4xx errors (except 429 rate limit)
                            if 400 <= exc.response.status_code < 500 and exc.response.status_code != 429:
                                raise
                            attempts += 1
                            if attempts > MAX_CHUNK_RETRIES:
                                raise
                            backoff = min(30.0, 2.0 ** min(attempts, 5))
                            logger.warning(
                                "facebook_chunk_retry",
                                offset=start_offset,
                                attempt=attempts,
                                backoff_sec=backoff,
                                error=str(exc),
                            )
                            await asyncio.sleep(backoff)
                        except (httpx.HTTPError, OSError) as exc:
                            attempts += 1
                            if attempts > MAX_CHUNK_RETRIES:
                                raise
                            backoff = min(30.0, 2.0 ** min(attempts, 5))
                            logger.warning(
                                "facebook_chunk_retry",
                                offset=start_offset,
                                attempt=attempts,
                                backoff_sec=backoff,
                                error=str(exc),
                            )
                            await asyncio.sleep(backoff)

            # Phase 3: Finish & publish metadata
            fin_resp = await client.post(
                endpoint,
                data={
                    "upload_phase": "finish",
                    "upload_session_id": session_id,
                    "title": seo.title[:100],
                    "description": caption,
                    "access_token": self.page_access_token,
                },
            )
            fin_resp.raise_for_status()

        url = f"https://www.facebook.com/{self.page_id}/videos/{video_id}"
        logger.info("facebook_upload_succeeded", video_id=video_id, page_id=self.page_id)
        return UploadResult(platform=self.platform, remote_id=video_id, remote_url=url)
