"""Tests for strict AI SEO output schema and deterministic fallback."""

from __future__ import annotations

from publisher.ai.schemas import SEOOutput
from publisher.ai.seo_engine import build_deterministic_seo


def test_seo_schema_normalizes_hashtags_and_strips_urls() -> None:
    seo = SEOOutput(
        title="Breaking update https://bad.example",
        description="Official report confirmed https://bad.example/link",
        tags=["news", "News", "  dhaka  "],
        hashtags=["Breaking", "#breaking", "Bangladesh News"],
        playlist_key="breaking_news",
        facebook_caption="Latest update from the newsroom.",
        short_caption="Short update.",
    )
    assert "https://" not in seo.title
    assert "https://" not in seo.description
    assert seo.tags == ["news", "dhaka"]
    assert seo.hashtags == ["#Breaking", "#BangladeshNews"]


def test_deterministic_fallback_preserves_editor_text() -> None:
    note = "রাজধানীতে আজ গুরুত্বপূর্ণ সংবাদ সম্মেলন অনুষ্ঠিত হয়েছে।"
    seo = build_deterministic_seo(note, "news_001")
    assert seo.title.startswith("রাজধানীতে")
    assert seo.playlist_key == "general_news"
    assert "#BanglaNews" in seo.hashtags
