"""Regression tests for Remote Owner OAuth Approval and Brand Account Manager flows."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from publisher.accounts import extract_oauth_code_and_state, read_account_connection_mode
from publisher.config import Settings
from publisher.dashboard import accounts_routes
from publisher.dashboard.app import STATIC_INDEX, create_dashboard_app


def _make_dummy_client_secret(tmp_path: Path) -> Path:
    secret_file = tmp_path / "youtube_client_secret.json"
    secret_file.write_text(
        json.dumps(
            {
                "installed": {
                    "client_id": "1234567890-testclient.apps.googleusercontent.com",
                    "client_secret": "GOCSPX-test-secret-value",
                    "auth_uri": "https://accounts.google.com/o/oauth2/v2/auth",
                    "token_uri": "https://oauth2.googleapis.com/token",
                    "redirect_uris": ["http://127.0.0.1"],
                }
            }
        ),
        encoding="utf-8",
    )
    return secret_file


def test_extract_oauth_code_and_state_variants() -> None:
    url = "http://127.0.0.1:8787/api/oauth/google/callback?state=st_abc123&code=4%2F0AfJohTestCode99&scope=youtube"
    code, state, err = extract_oauth_code_and_state(url)
    assert code == "4/0AfJohTestCode99"
    assert state == "st_abc123"
    assert err == ""

    raw_code, raw_state, raw_err = extract_oauth_code_and_state("4/0ArawCodeOnly12345")
    assert raw_code == "4/0ArawCodeOnly12345"
    assert raw_state == ""
    assert raw_err == ""

    err_code, _, err_val = extract_oauth_code_and_state(
        "http://127.0.0.1:8787/api/oauth/google/callback?error=access_denied"
    )
    assert err_code == ""
    assert err_val == "access_denied"


def test_brand_manager_start_and_empty_channel_hint(tmp_path: Path) -> None:
    secret_file = _make_dummy_client_secret(tmp_path)
    settings = Settings(
        _env_file=None,
        dashboard_auth_enabled=False,
        youtube_client_secret_path=str(secret_file),
    )
    app = create_dashboard_app(settings_override=settings)
    client = TestClient(app)

    r_start = client.get("/api/oauth/google/start?mode=brand_manager", follow_redirects=False)
    assert r_start.status_code == 302
    loc = r_start.headers["location"]
    assert "accounts.google.com/o/oauth2/v2/auth" in loc
    assert "select_account" in loc

    # Extract generated state and simulate Google returning 0 channels (Studio Editor / wrong account)
    from urllib.parse import parse_qs, urlparse

    state = parse_qs(urlparse(loc).query)["state"][0]
    assert accounts_routes._PENDING_OAUTH[state]["connection_mode"] == "brand_manager"

    with patch.object(
        accounts_routes,
        "exchange_google_code",
        new=AsyncMock(return_value=({"access_token": "tok"}, [], "editor@example.com")),
    ):
        r_cb = client.get(
            f"/api/oauth/google/callback?state={state}&code=4/0Atestcode123",
            follow_redirects=False,
        )
    assert r_cb.status_code == 302
    assert "oauth_error=no_channel_brand_hint" in r_cb.headers["location"]


def test_remote_owner_link_and_complete_flow(tmp_path: Path) -> None:
    secret_file = _make_dummy_client_secret(tmp_path)
    settings = Settings(
        _env_file=None,
        dashboard_auth_enabled=False,
        youtube_client_secret_path=str(secret_file),
    )
    app = create_dashboard_app(settings_override=settings)
    client = TestClient(app)

    r_link = client.post("/api/oauth/google/remote-link", json={"note": "Main News Channel"})
    assert r_link.status_code == 200
    link_data = r_link.json()
    assert link_data["ok"] is True
    assert link_data["expires_in_minutes"] == 30
    assert "accounts.google.com" in link_data["auth_url"]
    assert "select_account" in link_data["auth_url"]
    assert link_data["state"] in link_data["auth_url"]
    assert "Allow" in link_data["share_message"]

    pasted_url = (
        f"http://127.0.0.1:8787/api/oauth/google/callback"
        f"?state={link_data['state']}&code=4/0AownerApprovedCode777"
    )
    with patch.object(
        accounts_routes,
        "exchange_google_code",
        new=AsyncMock(return_value=({"access_token": "x"}, [], "nobody@test.com")),
    ):
        r_empty = client.post(
            "/api/oauth/google/remote-complete",
            json={"callback_url_or_code": pasted_url},
        )
    assert r_empty.status_code == 400
    assert "Brand Account" in r_empty.json()["detail"]

    # Also verify token-file metadata reader for both brand_manager and remote_owner
    tok_path = tmp_path / "acct_remote.json"
    tok_path.write_text(
        json.dumps({"refresh_token": "1//abc", "connection_mode": "remote_owner"}),
        encoding="utf-8",
    )
    assert read_account_connection_mode(tok_path) == "remote_owner"

    tok_brand = tmp_path / "acct_brand.json"
    tok_brand.write_text(
        json.dumps({"refresh_token": "1//xyz", "connection_mode": "brand_manager"}),
        encoding="utf-8",
    )
    assert read_account_connection_mode(tok_brand) == "brand_manager"


def test_remote_import_token_file_validation(tmp_path: Path) -> None:
    secret_file = _make_dummy_client_secret(tmp_path)
    settings = Settings(
        _env_file=None,
        dashboard_auth_enabled=False,
        youtube_client_secret_path=str(secret_file),
    )
    app = create_dashboard_app(settings_override=settings)
    client = TestClient(app)

    # Invalid JSON rejected cleanly
    r_bad = client.post(
        "/api/oauth/google/import-token-file",
        files={"file": ("token.json", b"{not-json", "application/json")},
    )
    assert r_bad.status_code == 400

    # Valid JSON missing token fields rejected cleanly
    r_missing = client.post(
        "/api/oauth/google/import-token-file",
        files={"file": ("token.json", json.dumps({"foo": "bar"}).encode(), "application/json")},
    )
    assert r_missing.status_code == 400

    # Valid token returning 0 channels triggers Brand Account hint
    with patch.object(
        accounts_routes,
        "verify_youtube_token_and_channels",
        new=AsyncMock(return_value=({"refresh_token": "1//ok"}, [], "user@test.com")),
    ):
        r_no_ch = client.post(
            "/api/oauth/google/import-token-file",
            files={
                "file": (
                    "token.json",
                    json.dumps({"refresh_token": "1//ok"}).encode(),
                    "application/json",
                )
            },
        )
    assert r_no_ch.status_code == 400
    assert "Brand Account" in r_no_ch.json()["detail"]


def test_remote_owner_and_brand_manager_ui_controls_present() -> None:
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for elem_id in (
        "btn-brand-manager-signin",
        "yt-brand-manager-box",
        "btn-start-brand-oauth",
        "btn-toggle-remote-owner",
        "yt-remote-owner-box",
        "btn-gen-remote-link",
        "btn-copy-remote-msg",
        "yt-remote-callback-input",
        "btn-complete-remote-oauth",
        "yt-remote-token-file",
        "btn-upload-remote-token",
    ):
        assert elem_id in html
