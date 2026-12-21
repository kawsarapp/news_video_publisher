"""YouTube Data API v3 async resumable uploader (no blocking SDK overhead)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import structlog

from publisher.ai.schemas import SEOOutput
from publisher.db.models import Platform
from publisher.uploaders.base import BaseUploader, UploadResult

logger = structlog.get_logger(__name__)

YOUTUBE_UPLOAD_INIT_URL = (
    "https://www.googleapis.com/upload/youtube/v3/videos"
    "?uploadType=resumable&part=snippet,status"
)
YOUTUBE_PLAYLIST_ITEMS_URL = "https://www.googleapis.com/youtube/v3/playlistItems?part=snippet"
YOUTUBE_THUMBNAILS_URL = "https://www.googleapis.com/upload/youtube/v3/thumbnails/set"
TOKEN_URL = "https://oauth2.googleapis.com/token"


class YouTubeUploader(BaseUploader):
    """Uploads videos to YouTube with metadata, optional thumbnail, and playlist mapping."""

    platform = Platform.YOUTUBE

    def __init__(
        self,
        *,
        client_secret_path: Path,
        token_path: Path,
        playlist_map: dict[str, str] | None = None,
        privacy_status: str = "unlisted",
        timeout_seconds: float = 120.0,
    ) -> None:
        self.client_secret_path = client_secret_path
        self.token_path = token_path
        self.playlist_map = playlist_map or {}
        # Safe default: "unlisted" until newsroom verifies live automation
        self.privacy_status = privacy_status
        self.timeout_seconds = timeout_seconds

    async def _get_access_token(self, client: httpx.AsyncClient) -> str:
        """Refresh OAuth access token from stored refresh_token JSON."""
        token_data: dict[str, Any] = json.loads(self.token_path.read_text(encoding="utf-8"))
        if token_data.get("refresh_token") and self.client_secret_path.is_file():
            secret_raw = json.loads(self.client_secret_path.read_text(encoding="utf-8"))
            creds = secret_raw.get("installed") or secret_raw.get("web") or secret_raw
            resp = await client.post(
                TOKEN_URL,
                data={
                    "client_id": creds["client_id"],
                    "client_secret": creds["client_secret"],
                    "refresh_token": token_data["refresh_token"],
                    "grant_type": "refresh_token",
                },
            )
            resp.raise_for_status()
            return str(resp.json()["access_token"])

        if token_data.get("access_token"):
            return str(token_data["access_token"])
        raise ValueError("YouTube token file missing refresh_token and access_token.")

    def build_snippet_payload(self, seo: SEOOutput) -> dict[str, Any]:
        """Build safe YouTube snippet + status JSON payload."""
        hashtags_line = " ".join(seo.hashtags[:5])
        description = seo.description
        if hashtags_line and hashtags_line not in description:
            description = f"{description}\n\n{hashtags_line}".strip()
        return {
            "snippet": {
                "title": seo.title[:100],
                "description": description[:5000],
                "tags": seo.tags[:25],
                "categoryId": "25",  # News & Politics
            },
            "status": {
                "privacyStatus": self.privacy_status,
                "selfDeclaredMadeForKids": False,
            },
        }

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        file_size = video_path.stat().st_size
        metadata = self.build_snippet_payload(seo)

        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            access_token = await self._get_access_token(client)
            auth_headers = {"Authorization": f"Bearer {access_token}"}

            init_resp = await client.post(
                YOUTUBE_UPLOAD_INIT_URL,
                headers={
                    **auth_headers,
                    "Content-Type": "application/json; charset=UTF-8",
                    "X-Upload-Content-Length": str(file_size),
                    "X-Upload-Content-Type": "video/*",
                },
                json=metadata,
            )
            init_resp.raise_for_status()
            upload_url = init_resp.headers["Location"]

            with video_path.open("rb") as handle:
                upload_resp = await client.put(
                    upload_url,
                    headers={"Content-Type": "video/*"},
                    content=handle.read(),
                )
            upload_resp.raise_for_status()
            video_id = str(upload_resp.json()["id"])

            playlist_id = self.playlist_map.get(seo.playlist_key)
            if playlist_id:
                pl_resp = await client.post(
                    YOUTUBE_PLAYLIST_ITEMS_URL,
                    headers=auth_headers,
                    json={
                        "snippet": {
                            "playlistId": playlist_id,
                            "resourceId": {"kind": "youtube#video", "videoId": video_id},
                        }
                    },
                )
                pl_resp.raise_for_status()

            if thumbnail_path and thumbnail_path.is_file():
                thumb_resp = await client.post(
                    YOUTUBE_THUMBNAILS_URL,
                    params={"videoId": video_id},
                    headers={**auth_headers, "Content-Type": "application/octet-stream"},
                    content=thumbnail_path.read_bytes(),
                )
                thumb_resp.raise_for_status()

        url = f"https://www.youtube.com/watch?v={video_id}"
        logger.info("youtube_upload_succeeded", video_id=video_id, playlist_id=playlist_id)
        return UploadResult(platform=self.platform, remote_id=video_id, remote_url=url)
