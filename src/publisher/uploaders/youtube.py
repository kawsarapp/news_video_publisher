"""YouTube Data API v3 async 16 MB Chunked Resumable Uploader.

Built for 10-15 GB+ news videos on unstable networks:
- Constant ~16 MB RAM footprint (never reads full video into memory).
- Automatic byte-exact resume via Google `308 Resume Incomplete` Range queries
  whenever the network drops or flickers mid-upload.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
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

# 32 MB chunk (multiple of Google's required 256 KB granularity) for maximum fiber throughput
DEFAULT_CHUNK_SIZE = 32 * 1024 * 1024
MAX_CHUNK_RETRIES = 12

ProgressCallback = Callable[[int, float, float], Awaitable[None]]


def parse_resume_range_header(range_header: str | None) -> int:
    """Parse Google's `Range: bytes=0-16777215` header and return next byte offset."""
    if not range_header or "-" not in range_header:
        return 0
    try:
        end_str = range_header.rsplit("-", maxsplit=1)[1].strip()
        return int(end_str) + 1
    except ValueError:
        return 0


class YouTubeUploader(BaseUploader):
    """Uploads large videos to YouTube with 16 MB resumable chunks, thumbnails & playlists."""

    platform = Platform.YOUTUBE

    def __init__(
        self,
        *,
        client_secret_path: Path,
        token_path: Path,
        playlist_map: dict[str, str] | None = None,
        privacy_status: str = "unlisted",
        timeout_seconds: float = 180.0,
        chunk_size: int = DEFAULT_CHUNK_SIZE,
        on_progress: ProgressCallback | None = None,
    ) -> None:
        self.client_secret_path = client_secret_path
        self.token_path = token_path
        self.playlist_map = playlist_map or {}
        self.privacy_status = privacy_status
        self.timeout_seconds = timeout_seconds
        self.chunk_size = max(256 * 1024, chunk_size)
        self.on_progress = on_progress

    async def _get_access_token(self, client: httpx.AsyncClient | None = None) -> str:
        """Refresh OAuth access token from stored refresh_token JSON."""
        token_data: dict[str, Any] = json.loads(self.token_path.read_text(encoding="utf-8"))
        if token_data.get("refresh_token") and self.client_secret_path.is_file():
            secret_raw = json.loads(self.client_secret_path.read_text(encoding="utf-8"))
            creds = secret_raw.get("installed") or secret_raw.get("web") or secret_raw
            data = {
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
                "refresh_token": token_data["refresh_token"],
                "grant_type": "refresh_token",
            }
            if client is not None:
                resp = await client.post(TOKEN_URL, data=data)
                resp.raise_for_status()
                return str(resp.json()["access_token"])
            async with httpx.AsyncClient(timeout=25.0) as tmp_client:
                resp = await tmp_client.post(TOKEN_URL, data=data)
                resp.raise_for_status()
                return str(resp.json()["access_token"])

        if token_data.get("access_token"):
            return str(token_data["access_token"])
        raise ValueError("YouTube token file missing refresh_token and access_token.")

    async def get_access_token(self, client: httpx.AsyncClient | None = None) -> str:
        """Public wrapper to obtain a fresh OAuth access token."""
        return await self._get_access_token(client)

    def build_snippet_payload(self, seo: SEOOutput) -> dict[str, Any]:
        """Build safe YouTube snippet + status JSON payload."""
        hashtags_line = " ".join(seo.hashtags[:8])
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

    async def _query_server_offset(
        self, client: httpx.AsyncClient, upload_url: str, total_size: int
    ) -> int:
        """Ask Google how many bytes have already been received for this resumable session."""
        resp = await client.put(
            upload_url,
            headers={"Content-Range": f"bytes */{total_size}", "Content-Length": "0"},
        )
        if resp.status_code == 308:
            return parse_resume_range_header(resp.headers.get("Range"))
        if resp.status_code in (200, 201):
            return total_size
        return 0

    async def _upload_file_resumable(
        self,
        client: httpx.AsyncClient,
        upload_url: str,
        video_path: Path,
        total_size: int,
    ) -> dict[str, Any]:
        """Stream file in 16 MB chunks with automatic network-drop recovery."""
        offset = 0
        consecutive_errors = 0
        total_mb = round(total_size / (1024 * 1024), 2)

        with video_path.open("rb") as handle:
            while offset < total_size:
                handle.seek(offset)
                chunk = handle.read(self.chunk_size)
                if not chunk:
                    break
                end_byte = offset + len(chunk) - 1
                headers = {
                    "Content-Type": "video/*",
                    "Content-Length": str(len(chunk)),
                    "Content-Range": f"bytes {offset}-{end_byte}/{total_size}",
                }
                try:
                    resp = await client.put(upload_url, headers=headers, content=chunk)
                    if resp.status_code in (200, 201):
                        if self.on_progress:
                            await self.on_progress(100, total_mb, total_mb)
                        return dict(resp.json())
                    if resp.status_code == 308:
                        offset = parse_resume_range_header(resp.headers.get("Range")) or (
                            end_byte + 1
                        )
                        consecutive_errors = 0
                        if self.on_progress:
                            pct = min(99, int((offset / total_size) * 100))
                            await self.on_progress(pct, round(offset / (1024 * 1024), 2), total_mb)
                        continue
                    if resp.status_code in (429, 500, 502, 503, 504):
                        raise httpx.HTTPStatusError(
                            f"Transient HTTP {resp.status_code}",
                            request=resp.request,
                            response=resp,
                        )
                    resp.raise_for_status()
                except (httpx.HTTPError, OSError) as exc:
                    consecutive_errors += 1
                    if consecutive_errors > MAX_CHUNK_RETRIES:
                        raise
                    backoff = min(30.0, 2.0 ** min(consecutive_errors, 5))
                    logger.warning(
                        "youtube_chunk_retry",
                        offset_mb=round(offset / (1024 * 1024), 2),
                        attempt=consecutive_errors,
                        backoff_sec=backoff,
                        error=str(exc),
                    )
                    await asyncio.sleep(backoff)
                    try:
                        queried = await self._query_server_offset(client, upload_url, total_size)
                        if queried >= 0:
                            offset = queried
                    except (httpx.HTTPError, OSError):
                        pass

        raise RuntimeError("Resumable upload ended without final YouTube video ID.")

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

            body = await self._upload_file_resumable(client, upload_url, video_path, file_size)
            video_id = str(body["id"])

            # Refresh token before post-upload metadata calls (15 GB uploads can exceed 60 min!)
            # Isolate playlist/thumbnail failures so a live uploaded video_id is NEVER lost.
            playlist_id = self.playlist_map.get(seo.playlist_key)
            if playlist_id or (thumbnail_path and thumbnail_path.is_file()):
                try:
                    fresh_token = await self._get_access_token(client)
                    fresh_headers = {"Authorization": f"Bearer {fresh_token}"}
                except (httpx.HTTPError, OSError, ValueError):
                    fresh_headers = auth_headers

                if playlist_id:
                    try:
                        pl_resp = await client.post(
                            YOUTUBE_PLAYLIST_ITEMS_URL,
                            headers=fresh_headers,
                            json={
                                "snippet": {
                                    "playlistId": playlist_id,
                                    "resourceId": {"kind": "youtube#video", "videoId": video_id},
                                }
                            },
                        )
                        pl_resp.raise_for_status()
                    except (httpx.HTTPError, OSError) as exc:
                        logger.warning("youtube_playlist_attach_failed", video_id=video_id, error=str(exc))

                if thumbnail_path and thumbnail_path.is_file():
                    try:
                        thumb_resp = await client.post(
                            YOUTUBE_THUMBNAILS_URL,
                            params={"videoId": video_id},
                            headers={**fresh_headers, "Content-Type": "application/octet-stream"},
                            content=thumbnail_path.read_bytes(),
                        )
                        thumb_resp.raise_for_status()
                    except (httpx.HTTPError, OSError) as exc:
                        logger.warning("youtube_thumbnail_attach_failed", video_id=video_id, error=str(exc))

        url = f"https://www.youtube.com/watch?v={video_id}"
        logger.info("youtube_upload_succeeded", video_id=video_id, playlist_id=playlist_id)
        return UploadResult(platform=self.platform, remote_id=video_id, remote_url=url)
