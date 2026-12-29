"""Additional platform uploaders: Telegram Channel, TikTok, X (Twitter), Instagram Reels."""

from __future__ import annotations

from pathlib import Path

import httpx
import structlog

from publisher.ai.schemas import SEOOutput
from publisher.db.models import Platform
from publisher.uploaders.base import BaseUploader, UploadResult

logger = structlog.get_logger(__name__)


class TelegramChannelUploader(BaseUploader):
    """Posts video + news caption directly to an official Telegram Channel."""

    platform = Platform.TELEGRAM_CHANNEL

    def __init__(self, *, bot_token: str, channel_id: str, timeout_seconds: float = 120.0) -> None:
        self.bot_token = bot_token
        self.channel_id = channel_id
        self.timeout_seconds = timeout_seconds

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        caption = f"{seo.title}\n\n{seo.short_caption}\n\n{' '.join(seo.hashtags[:6])}"[:1020]
        url = f"https://api.telegram.org/bot{self.bot_token}/sendVideo"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            with video_path.open("rb") as handle:
                resp = await client.post(
                    url,
                    data={"chat_id": self.channel_id, "caption": caption},
                    files={"video": (video_path.name, handle, "video/mp4")},
                )
                resp.raise_for_status()
                msg_id = str(resp.json()["result"]["message_id"])
        logger.info("telegram_channel_post_succeeded", channel=self.channel_id, msg_id=msg_id)
        return UploadResult(platform=self.platform, remote_id=msg_id, remote_url=None)


class TikTokUploader(BaseUploader):
    """TikTok Content Posting API v2 uploader (inbox/draft or direct post)."""

    platform = Platform.TIKTOK

    def __init__(self, *, access_token: str, timeout_seconds: float = 120.0) -> None:
        self.access_token = access_token
        self.timeout_seconds = timeout_seconds

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        file_size = video_path.stat().st_size
        headers = {
            "Authorization": f"Bearer {self.access_token}",
            "Content-Type": "application/json; charset=UTF-8",
        }
        init_payload = {
            "post_info": {
                "title": f"{seo.short_caption} {' '.join(seo.hashtags[:5])}"[:150],
                "privacy_level": "SELF_ONLY",
            },
            "source_info": {
                "source": "FILE_UPLOAD",
                "video_size": file_size,
                "chunk_size": file_size,
                "total_chunk_count": 1,
            },
        }
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            init_resp = await client.post(
                "https://open.tiktokapis.com/v2/post/publish/video/init/",
                headers=headers,
                json=init_payload,
            )
            init_resp.raise_for_status()
            data = init_resp.json().get("data", {})
            upload_url = data["upload_url"]
            publish_id = str(data["publish_id"])

            with video_path.open("rb") as handle:
                put_resp = await client.put(
                    upload_url,
                    headers={
                        "Content-Type": "video/mp4",
                        "Content-Range": f"bytes 0-{file_size - 1}/{file_size}",
                    },
                    content=handle.read(),
                )
                put_resp.raise_for_status()

        logger.info("tiktok_upload_succeeded", publish_id=publish_id)
        return UploadResult(platform=self.platform, remote_id=publish_id, remote_url=None)


class InstagramReelsUploader(BaseUploader):
    """Instagram Reels uploader via Meta Graph API (requires public video_url e.g. R2)."""

    platform = Platform.INSTAGRAM

    def __init__(
        self,
        *,
        ig_user_id: str,
        access_token: str,
        public_video_url: str = "",
        timeout_seconds: float = 60.0,
    ) -> None:
        self.ig_user_id = ig_user_id
        self.access_token = access_token
        self.public_video_url = public_video_url
        self.timeout_seconds = timeout_seconds

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        if not self.public_video_url:
            raise ValueError("Instagram Reels requires a public R2 video_url.")
        caption = f"{seo.short_caption}\n\n{' '.join(seo.hashtags[:10])}"[:2000]
        base = f"https://graph.facebook.com/v21.0/{self.ig_user_id}"
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            c_resp = await client.post(
                f"{base}/media",
                data={
                    "media_type": "REELS",
                    "video_url": self.public_video_url,
                    "caption": caption,
                    "access_token": self.access_token,
                },
            )
            c_resp.raise_for_status()
            creation_id = str(c_resp.json()["id"])

            pub_resp = await client.post(
                f"{base}/media_publish",
                data={"creation_id": creation_id, "access_token": self.access_token},
            )
            pub_resp.raise_for_status()
            media_id = str(pub_resp.json()["id"])

        logger.info("instagram_reels_published", media_id=media_id)
        return UploadResult(platform=self.platform, remote_id=media_id, remote_url=None)


class XUploader(BaseUploader):
    """X (Twitter) v2 post uploader (publishes short caption + hashtags)."""

    platform = Platform.X

    def __init__(self, *, bearer_or_oauth_token: str, timeout_seconds: float = 30.0) -> None:
        self.token = bearer_or_oauth_token
        self.timeout_seconds = timeout_seconds

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        text = f"{seo.short_caption} {' '.join(seo.hashtags[:4])}"[:275]
        async with httpx.AsyncClient(timeout=self.timeout_seconds) as client:
            resp = await client.post(
                "https://api.x.com/2/tweets",
                headers={"Authorization": f"Bearer {self.token}"},
                json={"text": text},
            )
            resp.raise_for_status()
            tweet_id = str(resp.json()["data"]["id"])
        return UploadResult(
            platform=self.platform,
            remote_id=tweet_id,
            remote_url=f"https://x.com/i/web/status/{tweet_id}",
        )
