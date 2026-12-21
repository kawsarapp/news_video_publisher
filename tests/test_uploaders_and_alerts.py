"""Unit tests for Phase 2 YouTube/Facebook payload builders and Telegram alerts."""

from __future__ import annotations

import asyncio
from pathlib import Path

from publisher.ai.schemas import SEOOutput
from publisher.notifications.telegram import send_telegram_alert
from publisher.uploaders.facebook import FacebookUploader
from publisher.uploaders.youtube import YouTubeUploader


def _sample_seo() -> SEOOutput:
    return SEOOutput(
        title="Breaking Dhaka Metro Update",
        description="Official transit update released today.",
        tags=["dhaka", "metro", "news"],
        hashtags=["#Breaking", "#DhakaNews"],
        playlist_key="breaking_news",
        facebook_caption="New Dhaka metro update announced today.",
        short_caption="Dhaka metro update.",
    )


def test_youtube_snippet_payload_defaults_unlisted() -> None:
    uploader = YouTubeUploader(
        client_secret_path=Path("client_secret.json"),
        token_path=Path("token.json"),
        playlist_map={"breaking_news": "PL123456"},
    )
    payload = uploader.build_snippet_payload(_sample_seo())
    assert payload["snippet"]["title"] == "Breaking Dhaka Metro Update"
    assert payload["snippet"]["categoryId"] == "25"
    assert "#Breaking #DhakaNews" in payload["snippet"]["description"]
    assert payload["status"]["privacyStatus"] == "unlisted"


def test_facebook_caption_appends_hashtags() -> None:
    uploader = FacebookUploader(page_id="12345", page_access_token="dummy")
    caption = uploader.build_caption(_sample_seo())
    assert "New Dhaka metro update announced today." in caption
    assert "#Breaking #DhakaNews" in caption


def test_telegram_alert_skips_when_unconfigured() -> None:
    sent = asyncio.run(send_telegram_alert(bot_token="", chat_id="", message="test"))
    assert sent is False
