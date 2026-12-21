"""Tests for Cloudflare R2 helpers and authorized Telegram Kill-Switch commands."""

from __future__ import annotations

import pytest

from publisher.config import Settings
from publisher.notifications.telegram_commands import parse_admin_command
from publisher.queue.worker import r2_staging_enabled
from publisher.uploaders.r2 import build_r2_endpoint_url


def test_r2_staging_toggle_is_opt_in() -> None:
    s_off = Settings(
        enable_r2_staging=False,
        r2_account_id="acc",
        r2_bucket="bkt",
        r2_access_key_id="ak",
        r2_secret_access_key="sk",
    )
    assert r2_staging_enabled(s_off) is False

    s_on = Settings(
        enable_r2_staging=True,
        r2_account_id="acc",
        r2_bucket="bkt",
        r2_access_key_id="ak",
        r2_secret_access_key="sk",
    )
    assert r2_staging_enabled(s_on) is True

    s_missing_keys = Settings(enable_r2_staging=True, r2_account_id="acc", r2_bucket="")
    assert r2_staging_enabled(s_missing_keys) is False


def test_r2_endpoint_url() -> None:
    assert build_r2_endpoint_url("abc123") == "https://abc123.r2.cloudflarestorage.com"
    with pytest.raises(ValueError, match="account_id"):
        build_r2_endpoint_url("   ")


def test_telegram_admin_command_authorization() -> None:
    # Unauthorized sender is always rejected
    assert (
        parse_admin_command(text="/pause", sender_chat_id="999", admin_chat_id="123")
        == "unauthorized"
    )
    assert (
        parse_admin_command(text="/pause", sender_chat_id="123", admin_chat_id="") == "unauthorized"
    )
    # Authorized admin commands work
    assert parse_admin_command(text="/pause", sender_chat_id="123", admin_chat_id="123") == "pause"
    assert (
        parse_admin_command(text="/RESUME", sender_chat_id="123", admin_chat_id="123") == "resume"
    )
    assert (
        parse_admin_command(text="/status now", sender_chat_id="123", admin_chat_id="123")
        == "status"
    )
    assert parse_admin_command(text="/delete", sender_chat_id="123", admin_chat_id="123") == "unknown"
