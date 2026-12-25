"""Comprehensive cross-platform tests for v1.4.0 Enterprise features (#1-#7, #11, #12, #14)."""

from __future__ import annotations

from pathlib import Path

from publisher.cluster import build_helper_join_config
from publisher.dashboard.app import STATIC_INDEX
from publisher.dashboard.reports import (
    build_daily_telegram_report,
    build_editor_report_csv,
    detect_editor_key,
)
from publisher.db.models import VideoJob, YouTubeQuotaProject
from publisher.media.quality_guard import parse_ffmpeg_quality_stderr
from publisher.security.totp import (
    build_otpauth_uri,
    compute_totp,
    generate_telegram_otp,
    generate_totp_secret,
    hash_otp,
    verify_otp_hash,
    verify_totp,
)
from publisher.updater import is_newer_version, parse_semver
from publisher.uploaders.youtube_pool import (
    choose_next_available_project,
    is_quota_exceeded_error,
    save_pool_secret_file,
)


def test_youtube_quota_pool_rotation_and_secret_save(tmp_path: Path) -> None:
    p1 = save_pool_secret_file(
        tmp_path,
        "pool_a",
        {"installed": {"client_id": "id1", "client_secret": "sec1"}},
    )
    p2 = save_pool_secret_file(
        tmp_path,
        "pool_b",
        {"installed": {"client_id": "id2", "client_secret": "sec2"}},
    )
    projects = [
        YouTubeQuotaProject(
            id="1",
            name="pool_a",
            secret_path=str(p1),
            daily_limit_units=10000,
            used_units_today=9600,
            quota_date="2026-12-25",
            is_active=True,
        ),
        YouTubeQuotaProject(
            id="2",
            name="pool_b",
            secret_path=str(p2),
            daily_limit_units=10000,
            used_units_today=1600,
            quota_date="2026-12-25",
            is_active=True,
        ),
    ]
    chosen = choose_next_available_project(projects, cost_units=1600, today="2026-12-25")
    assert chosen is not None and chosen.name == "pool_b"
    assert is_quota_exceeded_error(RuntimeError("HTTP 403 quotaExceeded")) is True


def test_broadcast_quality_guard_detects_silence_black_and_freeze() -> None:
    bad_stderr = (
        "[silencedetect @ 0x1] silence_duration: 28.5\n"
        "[blackdetect @ 0x2] black_start:0 black_end:6.2 black_duration:6.2\n"
        "[freezedetect @ 0x3] lavfi.freezedetect.freeze_duration: 7.4\n"
    )
    report = parse_ffmpeg_quality_stderr(bad_stderr, duration_seconds=30.0)
    assert report.passed is False
    assert report.silent_ratio >= 0.90
    assert report.max_black_seconds >= 6.0
    assert report.max_freeze_seconds >= 7.0
    assert len(report.issues) == 3

    clean_report = parse_ffmpeg_quality_stderr("", duration_seconds=30.0)
    assert clean_report.passed is True
    assert clean_report.issues == []


def test_updater_semver_comparison() -> None:
    assert parse_semver("v1.4.0") == (1, 4, 0)
    assert is_newer_version("1.3.1", "v1.4.0") is True
    assert is_newer_version("1.4.0", "1.4.0") is False
    assert is_newer_version("1.4.0", "1.3.9") is False


def test_cluster_helper_join_config() -> None:
    cfg = build_helper_join_config(
        master_ip="192.168.1.10",
        pg_port=54332,
        redis_port=6379,
        db_password="secret",
        redis_password="rpass",
        shared_inbox_dir=r"\\192.168.1.50\Exports",
        worker_name="UploadPC-2",
    )
    assert cfg["DATABASE_URL"] == "postgresql+asyncpg://db:secret@192.168.1.10:54332/db"
    assert cfg["REDIS_URL"] == "redis://:rpass@192.168.1.10:6379/0"
    assert cfg["CLUSTER_ROLE"] == "worker"
    assert cfg["INBOX_INGEST_MODE"] == "copy"
    assert cfg["INBOX_DIR"] == r"\\192.168.1.50\Exports"


def test_editor_reports_key_telegram_and_utf8_bom_csv() -> None:
    j1 = VideoJob(
        bundle_name="editor_rahim__dhaka_news",
        video_path="/tmp/a.mp4",
        sha256_hash="a" * 64,
        file_size_bytes=1024,
        route_tag="all",
    )
    assert detect_editor_key(j1) == "editor_rahim"

    sample_report = {
        "days": 7,
        "totals": {"total": 10, "completed": 9, "failed": 1, "breaking": 2, "views": 5400, "mb": 850.5},
        "editors": [
            {
                "editor": "sports_desk",
                "total": 10,
                "completed": 9,
                "failed": 1,
                "success_rate_pct": 90.0,
                "breaking": 2,
                "total_mb": 850.5,
                "total_views": 5400,
            }
        ],
    }
    tg_text = build_daily_telegram_report(sample_report)
    assert "sports_desk" in tg_text
    assert "5400" in tg_text

    csv_bytes = build_editor_report_csv(sample_report)
    assert csv_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for Windows Excel
    assert "sports_desk" in csv_bytes.decode("utf-8-sig")


def test_pure_python_totp_and_telegram_otp_2fa() -> None:
    secret = generate_totp_secret()
    assert len(secret) >= 24
    uri = build_otpauth_uri(secret, account_name="chief_admin")
    assert uri.startswith("otpauth://totp/") and secret in uri

    fixed_ts = 1766700000
    code = compute_totp(secret, for_time=fixed_ts)
    assert len(code) == 6 and code.isdigit()
    assert verify_totp(secret, code, for_time=fixed_ts) is True
    assert verify_totp(secret, code, for_time=fixed_ts + 25) is True
    assert verify_totp(secret, "000000", for_time=fixed_ts) is False

    otp = generate_telegram_otp()
    assert len(otp) == 6 and otp.isdigit()
    h = hash_otp(otp)
    assert verify_otp_hash(otp, h) is True
    assert verify_otp_hash("999999", h) is False


def test_dashboard_v14_ui_controls_and_xss_safety() -> None:
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for elem_id in (
        "btn-check-update",
        "update-banner",
        "btn-yt-pool-add",
        "editors-report-tbody",
        "btn-send-report-tg",
        "cfg-quality-guard",
        "cfg-loudness-norm",
        "cfg-bilingual-srt",
        "cfg-yt-first-comment",
        "btn-autostart-on",
        "btn-cluster-join",
        "twofa-status-pill",
        "btn-2fa-setup-totp",
        "btn-takedown-private",
    ):
        assert elem_id in html
