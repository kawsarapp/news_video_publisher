"""Tests for Live Queue upgrades (bulk actions, filters, CSV) & Windows hardening."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from publisher.config import Settings
from publisher.dashboard.accounts_routes import _inspect_google_secret
from publisher.dashboard.app import STATIC_INDEX, BulkJobsRequest
from publisher.win_compat import fast_move_file, win_long_path


def test_win_long_path_adds_extended_prefix_only_on_windows() -> None:
    long_path = Path("D:/" + "news_folder/" * 25 + "ঢাকা_ব্রেকিং_নিউজ.mp4")
    assert len(str(long_path)) >= 240

    # Linux/macOS must remain untouched
    assert win_long_path(long_path, platform="linux") == long_path

    # Windows >= 240 chars gets \\?\ prefix
    prefixed = str(win_long_path(long_path, platform="win32"))
    assert prefixed.startswith("\\\\?\\")

    # Short Windows path remains untouched
    short_path = Path("D:/NewsExports/video.mp4")
    assert win_long_path(short_path, platform="win32") == short_path

    # UNC Windows long path gets \\?\UNC\
    unc_long = Path("\\\\NewsServer\\Exports\\" + "sub\\" * 55 + "clip.mp4")
    unc_prefixed = str(win_long_path(unc_long, platform="win32"))
    assert unc_prefixed.startswith("\\\\?\\UNC\\")


def test_fast_move_file_retries_on_windows_file_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = tmp_path / "inbox" / "clip.mp4"
    dst = tmp_path / "processing" / "clip.mp4"
    src.parent.mkdir(parents=True)
    src.write_bytes(b"mp4data")

    real_replace = __import__("os").replace
    attempts = {"count": 0}

    def flaky_replace(a: str, b: str) -> None:
        attempts["count"] += 1
        if attempts["count"] < 3:
            raise PermissionError("[WinError 32] The process cannot access the file")
        real_replace(a, b)

    monkeypatch.setattr("publisher.win_compat.os.replace", flaky_replace)
    monkeypatch.setattr("publisher.win_compat.shutil.move", flaky_replace)

    result = fast_move_file(src, dst, retries=5, delay_seconds=0.01)
    assert result == dst
    assert dst.read_bytes() == b"mp4data"
    assert not src.exists()
    assert attempts["count"] >= 3


def test_bulk_jobs_request_validation() -> None:
    req = BulkJobsRequest(action="boost_breaking", job_ids=["job-1", "job-2"])
    assert req.action == "boost_breaking"
    assert len(req.job_ids) == 2

    with pytest.raises(ValidationError):
        BulkJobsRequest(action="retry", job_ids=[])

    with pytest.raises(ValidationError):
        BulkJobsRequest(action="invalid_op", job_ids=["job-1"])  # type: ignore[arg-type]


def test_live_queue_ui_has_refresh_chips_bulk_and_csv_controls() -> None:
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for elem_id in (
        "btn-refresh-queue",
        "auto-refresh-select",
        "btn-export-csv",
        "route-filter",
        "sort-select",
        "queue-status-chips",
        "bulk-action-bar",
        "select-all-jobs",
        "btn-bulk-retry",
        "btn-bulk-boost",
        "btn-bulk-delete",
        "queue-updated-at",
        "yt-oauth-status-pill",
        "yt-oauth-setup-box",
        "btn-upload-yt-secret",
        "btn-save-yt-creds",
        "auth-setup-banner",
        "help-cli-box",
    ):
        assert elem_id in html
    # Zero personal/static strings hardcoded in public dashboard UI
    lower_html = html.lower()
    assert "mm tee" not in lower_html
    assert "mm_tee" not in lower_html
    assert "/home/kawsar" not in lower_html


def test_google_oauth_secret_inspector_and_first_run_auth_default(tmp_path: Path) -> None:
    # Fresh install defaults to auth enabled (First-Run Register Admin -> Login)
    fresh = Settings(_env_file=None)
    assert fresh.dashboard_auth_enabled is True

    missing = tmp_path / "missing.json"
    assert _inspect_google_secret(missing) == (False, "", "")

    secret_file = tmp_path / "client_secret.json"
    secret_file.write_text(
        '{"installed":{"client_id":"1234567890-abcdef1234567890.apps.googleusercontent.com",'
        '"client_secret":"GOCSPX-test-secret"}}',
        encoding="utf-8",
    )
    configured, ctype, preview = _inspect_google_secret(secret_file)
    assert configured is True
    assert ctype == "installed"
    assert "••••" in preview
