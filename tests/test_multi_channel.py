"""Tests for multi-channel account helpers, chmod 600 storage, and worker fan-out."""

from __future__ import annotations

import os
import stat
from pathlib import Path

from publisher.accounts import make_pkce_pair, save_account_secret
from publisher.config import Settings
from publisher.db.models import ConnectedAccount, Platform
from publisher.queue.worker import build_uploaders_from_accounts
from publisher.uploaders.facebook import FacebookUploader
from publisher.uploaders.youtube import YouTubeUploader


def test_pkce_and_secure_account_secret_storage(tmp_path: Path) -> None:
    verifier, challenge = make_pkce_pair()
    assert len(verifier) >= 40
    assert len(challenge) >= 40
    assert verifier != challenge

    path = save_account_secret(tmp_path, "acct-1", {"refresh_token": "tok"})
    assert path.is_file()
    if os.name != "nt":
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode == 0o600


def test_build_uploaders_from_multiple_channels_and_pages(tmp_path: Path) -> None:
    yt_secret = tmp_path / "yt_secret.json"
    yt_secret.write_text("{}", encoding="utf-8")

    yt_tok_1 = save_account_secret(tmp_path, "yt1", {"refresh_token": "r1"})
    yt_tok_2 = save_account_secret(tmp_path, "yt2", {"refresh_token": "r2"})
    fb_tok_1 = save_account_secret(
        tmp_path, "fb1", {"page_id": "111", "page_access_token": "fb_tok_1"}
    )

    accounts = [
        ConnectedAccount(
            id="yt1",
            platform=Platform.YOUTUBE,
            account_name="Channel One",
            external_id="UC1",
            is_active=True,
            privacy_status="unlisted",
            credentials_path=str(yt_tok_1),
        ),
        ConnectedAccount(
            id="yt2",
            platform=Platform.YOUTUBE,
            account_name="Channel Two",
            external_id="UC2",
            is_active=True,
            privacy_status="public",
            credentials_path=str(yt_tok_2),
        ),
        ConnectedAccount(
            id="fb1",
            platform=Platform.FACEBOOK,
            account_name="News Page 1",
            external_id="111",
            is_active=True,
            privacy_status="public",
            credentials_path=str(fb_tok_1),
        ),
    ]

    settings = Settings(dry_run=False, youtube_client_secret_path=str(yt_secret))
    labeled = build_uploaders_from_accounts(accounts, settings)
    assert len(labeled) == 3
    labels = [lbl for lbl, _ in labeled]
    assert "youtube:Channel One" in labels
    assert "youtube:Channel Two" in labels
    assert "facebook:News Page 1" in labels
    assert sum(1 for _, u in labeled if isinstance(u, YouTubeUploader)) == 2
    assert sum(1 for _, u in labeled if isinstance(u, FacebookUploader)) == 1
