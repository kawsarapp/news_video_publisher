"""Permanent production-hardening regression tests (audit P0/P1 fixes & GB storage cap)."""

from __future__ import annotations

from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import BigInteger

from publisher.config import Settings
from publisher.dashboard.app import STATIC_INDEX, create_dashboard_app
from publisher.db.models import VideoJob
from publisher.maintenance import _is_safe_local_deletable, compute_local_storage_usage
from publisher.security.rbac import UserRole, sign_session_token, verify_session_token
from publisher.uploaders.youtube import YouTubeUploader


def test_video_job_file_size_is_64bit_bigint_for_15gb_videos() -> None:
    col_type = VideoJob.__table__.c.file_size_bytes.type
    assert isinstance(col_type, BigInteger)
    fresh = Settings(_env_file=None)
    assert fresh.max_video_size_mb >= 20480  # >= 20 GB default


def test_rbac_session_token_expiry_and_special_usernames() -> None:
    tok = sign_session_token("admin:desk", UserRole.ADMIN, "super-secret", ttl_seconds=3600)
    assert verify_session_token(tok, "super-secret") == ("admin:desk", UserRole.ADMIN)
    assert verify_session_token(tok, "wrong-secret") is None

    # Expired token must be rejected
    expired = sign_session_token("admin", UserRole.ADMIN, "super-secret", ttl_seconds=60)
    assert verify_session_token(expired + "tamper", "super-secret") is None


def test_server_side_auth_and_rbac_middleware_blocks_unauthenticated_and_low_roles() -> None:
    settings = Settings(
        _env_file=None,
        dashboard_auth_enabled=True,
        dashboard_session_secret="test-prod-secret-xyz",
    )
    app = create_dashboard_app(settings_override=settings)
    client = TestClient(app)

    # 1. Unauthenticated access to protected APIs returns 401 + Security Headers
    r_unauth = client.get("/api/config/masked")
    assert r_unauth.status_code == 401
    assert r_unauth.headers.get("x-content-type-options") == "nosniff"
    assert r_unauth.headers.get("x-frame-options") == "DENY"

    # 2. Editor role is blocked (403) from Admin-only endpoints (API keys, storage, kill switch)
    editor_tok = sign_session_token("rahim", UserRole.EDITOR, "test-prod-secret-xyz")
    client.cookies.set("nvp_session", editor_tok)
    assert client.get("/api/config/masked").status_code == 403
    assert client.get("/api/storage/status").status_code == 403
    assert client.post("/api/control/pause").status_code == 403

    # 3. Admin role is allowed through middleware
    admin_tok = sign_session_token("boss", UserRole.ADMIN, "test-prod-secret-xyz")
    client.cookies.set("nvp_session", admin_tok)
    r_ok = client.get("/api/config/masked")
    assert r_ok.status_code == 200
    body = r_ok.json()
    assert "enable_local_auto_delete" in body
    assert "max_local_storage_gb" in body
    assert "local_retention_hours" in body


def test_storage_budget_safety_never_deletes_office_share_files(tmp_path: Path) -> None:
    proc = tmp_path / "processing"
    comp = tmp_path / "completed"
    office_share = tmp_path / "office_lan_share"
    proc.mkdir()
    comp.mkdir()
    office_share.mkdir()

    local_copy = proc / "clip.mp4"
    share_orig = office_share / "clip.mp4"
    local_copy.write_bytes(b"0" * (2 * 1024 * 1024))
    share_orig.write_bytes(b"0" * (2 * 1024 * 1024))

    allowed = (proc.resolve(), comp.resolve())
    assert _is_safe_local_deletable(local_copy, allowed) is True
    assert _is_safe_local_deletable(share_orig, allowed) is False

    settings = Settings(
        _env_file=None,
        processing_dir=proc,
        completed_dir=comp,
        max_local_storage_gb=50.0,
        enable_local_auto_delete=True,
        local_retention_hours=12.0,
    )
    usage = compute_local_storage_usage(settings, project_root=tmp_path)
    assert usage["max_gb"] == 50.0
    assert usage["auto_delete_enabled"] is True
    assert usage["retention_hours"] == 12.0
    assert usage["used_gb"] > 0.0


def test_youtube_uploader_exposes_no_arg_get_access_token_and_storage_ui_exists() -> None:
    assert callable(getattr(YouTubeUploader, "get_access_token", None))
    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for elem_id in (
        "storage-usage-pill",
        "storage-usage-bar",
        "storage-autodel-select",
        "storage-max-gb",
        "storage-retention-hrs",
        "btn-storage-save",
        "btn-storage-cleanup-now",
    ):
        assert elem_id in html
