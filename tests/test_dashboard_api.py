"""Tests for the local dashboard helper logic and HTML serving."""

from __future__ import annotations

from pathlib import Path

from publisher.config import Settings
from publisher.dashboard.app import STATIC_INDEX, _connection_badges


def test_dashboard_html_exists_and_is_safe() -> None:
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "News Video Publisher" in html
    assert "innerHTML" not in html  # Enforce XSS-safe DOM rendering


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
