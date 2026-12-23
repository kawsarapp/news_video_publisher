"""Tests for worker uploader selection and watcher bundle movement."""

from __future__ import annotations

from pathlib import Path

from publisher.config import Settings
from publisher.dashboard.accounts_routes import sanitize_route_tag
from publisher.queue.worker import build_active_uploaders
from publisher.security.validator import ValidatedFile
from publisher.uploaders.base import DryRunUploader
from publisher.uploaders.facebook import FacebookUploader
from publisher.uploaders.youtube import YouTubeUploader
from publisher.watcher.daemon import _move_bundle_to_processing, extract_title_from_filename
from publisher.watcher.inbox import ExportBundle


def test_extract_title_from_filename_and_sanitize_route() -> None:
    assert (
        extract_title_from_filename("breaking_ঢাকায়_নতুন_মেট্রোরেল-উদ্বোধন")
        == "ঢাকায় নতুন মেট্রোরেল উদ্বোধন"
    )
    assert extract_title_from_filename("sports_final_match") == "sports final match"
    assert sanitize_route_tag("MM Tee News!") == "mm_tee_news"
    assert sanitize_route_tag("   ") == "all"


def test_dry_run_always_uses_dry_run_uploaders() -> None:
    settings = Settings(dry_run=True, facebook_page_id="123", facebook_page_access_token="tok")
    uploaders = build_active_uploaders(settings)
    assert all(isinstance(u, DryRunUploader) for u in uploaders)


def test_live_mode_selects_configured_uploaders(tmp_path: Path) -> None:
    secret = tmp_path / "secret.json"
    token = tmp_path / "token.json"
    secret.write_text("{}", encoding="utf-8")
    token.write_text("{}", encoding="utf-8")

    settings = Settings(
        dry_run=False,
        youtube_client_secret_path=str(secret),
        youtube_token_path=str(token),
        facebook_page_id="999",
        facebook_page_access_token="fb_tok",
    )
    uploaders = build_active_uploaders(settings)
    assert any(isinstance(u, YouTubeUploader) for u in uploaders)
    assert any(isinstance(u, FacebookUploader) for u in uploaders)


def test_move_bundle_to_processing(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    processing = tmp_path / "processing"
    inbox.mkdir()

    video = inbox / "news_1.mp4"
    meta = inbox / "news_1.txt"
    video.write_bytes(b"abc")
    meta.write_text("title", encoding="utf-8")

    bundle = ExportBundle(
        stem="news_1",
        video=ValidatedFile(path=video, kind="video", size_bytes=3, sha256="a" * 64),
        metadata_file=ValidatedFile(path=meta, kind="text", size_bytes=5, sha256=""),
        thumbnail_file=None,
    )
    v_dst, m_dst, t_dst = _move_bundle_to_processing(bundle, processing)
    assert v_dst.exists() and not video.exists()
    assert m_dst is not None and m_dst.exists() and not meta.exists()
    assert t_dst is None
