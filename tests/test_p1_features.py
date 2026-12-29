"""Tests for P1 features: rich SEO, ffprobe quality gate, priority, and smart routing."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from publisher.ai.seo_engine import build_deterministic_seo
from publisher.db.models import ConnectedAccount, Platform
from publisher.queue.worker import filter_accounts_by_route
from publisher.security.media_probe import MediaQualityError, probe_video_quality
from publisher.watcher.inbox import detect_priority_and_route


def test_rich_deterministic_seo_has_detailed_description_and_tags() -> None:
    seo = build_deterministic_seo("ঢাকায় আজ নতুন মেট্রোরেল স্টেশন উদ্বোধন হয়েছে।", "news_1")
    assert len(seo.description) >= 120
    assert len(seo.tags) >= 8
    assert len(seo.hashtags) >= 6


def test_ffprobe_rejects_corrupt_mp4(tmp_path: Path) -> None:
    if not shutil.which("ffprobe"):
        pytest.skip("ffprobe not installed on test runner")
    corrupt = tmp_path / "corrupt.mp4"
    corrupt.write_bytes(b"\x00\x00\x00\x18ftypmp42not-a-real-video-stream")
    with pytest.raises(MediaQualityError):
        probe_video_quality(corrupt)


def test_breaking_news_priority_and_subfolder_routing(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    sports = inbox / "sports"
    sports.mkdir(parents=True)

    normal = inbox / "regular_01.mp4"
    breaking = inbox / "breaking_dhaka.mp4"
    sports_vid = sports / "cricket_01.mp4"

    assert detect_priority_and_route(normal, inbox) == (0, "all")
    assert detect_priority_and_route(breaking, inbox) == (10, "all")
    assert detect_priority_and_route(sports_vid, inbox) == (0, "sports")


def test_smart_channel_routing_filters_by_route_tag() -> None:
    accts = [
        ConnectedAccount(
            id="1",
            platform=Platform.YOUTUBE,
            account_name="Main All",
            external_id="UC1",
            route_tag="all",
            credentials_path="",
        ),
        ConnectedAccount(
            id="2",
            platform=Platform.YOUTUBE,
            account_name="Sports Channel",
            external_id="UC2",
            route_tag="sports",
            credentials_path="",
        ),
        ConnectedAccount(
            id="3",
            platform=Platform.YOUTUBE,
            account_name="Politics Channel",
            external_id="UC3",
            route_tag="politics",
            credentials_path="",
        ),
    ]
    routed = filter_accounts_by_route(accts, "sports")
    names = [a.account_name for a in routed]
    assert "Main All" in names
    assert "Sports Channel" in names
    assert "Politics Channel" not in names
