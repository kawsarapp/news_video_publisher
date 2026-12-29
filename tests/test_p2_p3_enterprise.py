"""Comprehensive tests for P2 & P3 features (#1, #2, #3, #4, #5, #6, #8, #9, #10)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx

from publisher.media.gpu_optimizer import detect_hardware_encoder, optimize_video_for_upload
from publisher.media.shorts import convert_to_vertical_short
from publisher.media.thumbnailer import generate_auto_thumbnail
from publisher.media.transcriber import TranscriptSegment, build_srt
from publisher.queue.retry_policy import classify_error_for_retry
from publisher.scheduling import compute_next_publish_time
from publisher.security.compliance import find_sensitive_keywords
from publisher.security.rbac import (
    UserRole,
    has_required_role,
    hash_password,
    sign_session_token,
    verify_password,
    verify_session_token,
)
from publisher.uploaders.youtube_extras import build_youtube_chapters


def test_srt_and_youtube_chapters_generation() -> None:
    segments = [
        TranscriptSegment(start=0.0, end=12.5, text="ঢাকায় আজ নতুন মেট্রোরেল স্টেশন উদ্বোধন।"),
        TranscriptSegment(start=35.2, end=52.0, text="যাত্রীদের সময় অর্ধেক কমে আসবে।"),
        TranscriptSegment(start=75.0, end=90.0, text="প্রকল্প পরিচালকের বক্তব্য।"),
    ]
    srt = build_srt(segments)
    assert "00:00:00,000 --> 00:00:12,500" in srt
    assert "00:00:35,200 --> 00:00:52,000" in srt

    chapters = build_youtube_chapters(segments)
    assert "00:00 মূল সংবাদ" in chapters
    assert "00:35 যাত্রীদের" in chapters
    assert "01:15 প্রকল্প" in chapters


def test_auto_thumbnail_and_vertical_short_on_real_mp4(tmp_path: Path) -> None:
    sample = Path("/tmp/nvp_test_3s.mp4")
    if not sample.is_file():
        return
    thumb = generate_auto_thumbnail(sample, tmp_path / "auto.jpg", sample_count=3)
    assert thumb is not None and thumb.is_file() and thumb.stat().st_size > 100

    short = convert_to_vertical_short(sample, tmp_path / "short.mp4", max_duration_seconds=2)
    assert short is not None and short.is_file() and short.stat().st_size > 1000


def test_drip_scheduler_spaces_regular_but_bypasses_breaking() -> None:
    now = datetime(2026, 12, 21, 10, 0, tzinfo=UTC)
    last = now - timedelta(minutes=2)

    slot = compute_next_publish_time(
        last_scheduled_at=last, drip_interval_minutes=15, priority=0, now=now
    )
    assert slot == last + timedelta(minutes=15)

    breaking_slot = compute_next_publish_time(
        last_scheduled_at=last, drip_interval_minutes=15, priority=10, now=now
    )
    assert breaking_slot is None


def test_compliance_sensitive_keywords_detection() -> None:
    hits = find_sensitive_keywords("হাইকোর্টে আজ নতুন মামলা দায়ের করা হয়েছে।")
    assert "মামলা" in hits
    assert "হাইকোর্ট" in hits
    assert find_sensitive_keywords("ঢাকায় আজ আবহাওয়া সুন্দর রয়েছে।") == []


def test_dlq_and_exponential_backoff_classifier() -> None:
    transient = classify_error_for_retry(TimeoutError("network"), attempt=0)
    assert transient.should_retry is True
    assert transient.delay_seconds == 60
    assert transient.send_to_dlq is False

    exhausted = classify_error_for_retry(TimeoutError("network"), attempt=3)
    assert exhausted.should_retry is False
    assert exhausted.send_to_dlq is True

    req = httpx.Request("POST", "https://example.com")
    resp = httpx.Response(403, request=req)
    perm = classify_error_for_retry(httpx.HTTPStatusError("403", request=req, response=resp), attempt=0)
    assert perm.should_retry is False
    assert perm.send_to_dlq is True


def test_rbac_passwords_tokens_and_roles() -> None:
    pw_hash = hash_password("Newsroom#2026")
    assert verify_password("Newsroom#2026", pw_hash) is True
    assert verify_password("wrong", pw_hash) is False

    tok = sign_session_token("admin_user", UserRole.ADMIN, "secret-key")
    parsed = verify_session_token(tok, "secret-key")
    assert parsed == ("admin_user", UserRole.ADMIN)
    assert verify_session_token(tok, "wrong-key") is None

    assert has_required_role(UserRole.ADMIN, UserRole.CHIEF) is True
    assert has_required_role(UserRole.EDITOR, UserRole.CHIEF) is False


def test_gpu_optimizer_detects_encoder_and_skips_small_video(tmp_path: Path) -> None:
    enc = detect_hardware_encoder()
    assert enc in {"h264_nvenc", "h264_vaapi", "libx264"}
    small = tmp_path / "small.mp4"
    small.write_bytes(b"0" * 1024)
    out = optimize_video_for_upload(small, tmp_path / "opt.mp4", min_size_mb=500)
    assert out == small
