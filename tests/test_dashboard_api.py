"""Tests for the local dashboard helper logic and HTML serving."""

from __future__ import annotations

from pathlib import Path

import pytest

from publisher.config import Settings
from publisher.dashboard.accounts_routes import _upsert_env_key, normalize_user_folder_path
from publisher.dashboard.analytics import mask_secret
from publisher.dashboard.app import (
    STATIC_INDEX,
    _connection_badges,
    _count_files,
    _upsert_env_file,
)


def test_mask_secret_hides_middle() -> None:
    assert mask_secret("") == ""
    assert mask_secret("short") == "••••"
    assert mask_secret("sk-proj-1234567890abcd") == "sk-p••••abcd"


def test_dashboard_html_exists_and_is_safe() -> None:
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "News Video Publisher" in html
    assert "innerHTML" not in html  # Enforce XSS-safe DOM rendering
    assert "job-modal" in html
    assert "dropzone" in html
    assert "api-config-form" in html
    assert "daily-chart" in html
    assert "health-modal" in html
    assert "toast-stack" in html


def test_upsert_env_and_count_files(tmp_path: Path) -> None:
    env = tmp_path / ".env"
    env.write_text("DRY_RUN=true\n", encoding="utf-8")
    _upsert_env_file(env, {"DRY_RUN": "false", "YOUTUBE_PRIVACY_STATUS": "unlisted"})
    text = env.read_text(encoding="utf-8")
    assert "DRY_RUN=false" in text
    assert "YOUTUBE_PRIVACY_STATUS=unlisted" in text

    (tmp_path / ".gitkeep").write_text("", encoding="utf-8")
    (tmp_path / "video.mp4").write_bytes(b"123")
    assert _count_files(tmp_path) == 1  # counts video.mp4, ignores dotfiles (.env, .gitkeep)


def test_connection_badges_never_leak_secrets(tmp_path: Path) -> None:
    secret = tmp_path / "s.json"
    token = tmp_path / "t.json"
    secret.write_text("{}", encoding="utf-8")
    token.write_text("{}", encoding="utf-8")

    settings = Settings(
        ai_provider="openai",
        ai_api_key="sk-dummy",
        youtube_client_secret_path=str(secret),
        youtube_token_path=str(token),
        r2_account_id="acc",
        r2_bucket="bkt",
        r2_access_key_id="ak",
        r2_secret_access_key="sk",
    )
    badges = _connection_badges(settings)
    assert badges == {
        "ai": True,
        "youtube": True,
        "r2": True,
        "facebook": False,
        "telegram": False,
    }


def test_windows_backslash_paths_in_env_upserts(tmp_path: Path) -> None:
    """Regression: Windows paths with \\N, \\U, \\t, \\1 must never trigger re.sub bad escape."""
    env = tmp_path / ".env"
    env.write_text("INBOX_DIR=./data/inbox\nYOUTUBE_TOKEN_PATH=./secrets/t.json\n", encoding="utf-8")

    win_export = r"D:\NewsExports\new\tab\1080p"
    win_users = r"C:\Users\Editor\Videos\News #1"

    _upsert_env_key(env, "INBOX_DIR", win_export)
    loaded = Settings(_env_file=env)
    assert str(loaded.inbox_dir) == win_export

    _upsert_env_file(
        env,
        {
            "INBOX_DIR": win_users,
            "YOUTUBE_TOKEN_PATH": r"C:\Users\new\secrets\youtube_token.json",
        },
    )
    reloaded = Settings(_env_file=env)
    assert str(reloaded.inbox_dir) == win_users
    assert reloaded.youtube_token_path == r"C:\Users\new\secrets\youtube_token.json"


def test_normalize_user_folder_path_windows_explorer_quotes() -> None:
    """Windows Explorer 'Copy as path' quotes, invisible LTR marks, and drive roots."""
    assert normalize_user_folder_path('  "D:\\News Exports"  ') == r"D:\News Exports"
    assert normalize_user_folder_path("\u202aC:\\Users\\Newsroom\\Exports\u202c") == r"C:\Users\Newsroom\Exports"
    assert normalize_user_folder_path("D:") == "D:\\"
    with pytest.raises(ValueError):
        normalize_user_folder_path("D:\\Bad*Path?Name")
    with pytest.raises(ValueError):
        normalize_user_folder_path('   ""   ')
