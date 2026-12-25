"""Tests for cross-platform Office LAN / SMB Network Share support (Windows & Linux)."""

from __future__ import annotations

from pathlib import Path

from publisher.dashboard.accounts_routes import normalize_user_folder_path
from publisher.dashboard.app import STATIC_INDEX
from publisher.network_share import (
    SeenFilesCache,
    fast_copy_file,
    is_network_share_path,
    parse_smb_target,
    probe_folder_access,
)
from publisher.security.validator import ValidatedFile
from publisher.watcher.daemon import _ingest_bundle_to_processing
from publisher.watcher.inbox import ExportBundle


def test_parse_smb_target_and_network_detection() -> None:
    win_unc = parse_smb_target(r"\\192.168.1.50\Exports\Sports")
    assert win_unc is not None
    assert win_unc.host == "192.168.1.50"
    assert win_unc.share == "Exports"
    assert win_unc.subpath == "Sports"
    assert win_unc.as_windows_unc() == r"\\192.168.1.50\Exports\Sports"
    assert win_unc.as_smb_url() == "smb://192.168.1.50/Exports/Sports"

    smb_url = parse_smb_target("smb://10.0.0.15/NewsShare/Daily")
    assert smb_url is not None
    assert smb_url.host == "10.0.0.15"
    assert smb_url.share == "NewsShare"
    assert smb_url.as_windows_unc() == r"\\10.0.0.15\NewsShare\Daily"

    assert is_network_share_path(r"\\192.168.1.50\Exports") is True
    assert is_network_share_path("smb://192.168.1.50/Exports") is True
    assert (
        is_network_share_path("/run/user/1000/gvfs/smb-share:server=192.168.1.50,share=exports")
        is True
    )
    assert is_network_share_path("./data/inbox") is False


def test_normalize_user_folder_path_accepts_windows_unc_and_linux_gvfs() -> None:
    assert normalize_user_folder_path(r' "\\192.168.1.50\Exports" ') == r"\\192.168.1.50\Exports"
    gvfs = "/run/user/1000/gvfs/smb-share:server=192.168.1.50,share=exports"
    assert normalize_user_folder_path(gvfs) == gvfs


def test_seen_files_cache_skips_unchanged_and_detects_modified(tmp_path: Path) -> None:
    cache_file = tmp_path / "seen.json"
    vid = tmp_path / "clip.mp4"
    vid.write_bytes(b"123456")

    cache = SeenFilesCache(cache_file)
    assert cache.is_seen(vid) is False
    cache.mark_seen(vid)
    assert cache.is_seen(vid) is True

    # Reload from disk (simulates watcher restart)
    reloaded = SeenFilesCache(cache_file)
    assert reloaded.is_seen(vid) is True

    # Modifying file size invalidates cache immediately
    vid.write_bytes(b"1234567890")
    assert reloaded.is_seen(vid) is False


def test_ingest_modes_copy_direct_and_move(tmp_path: Path) -> None:
    share = tmp_path / "office_share"
    proc = tmp_path / "local_processing"
    share.mkdir()

    # 1. Copy Mode (keeps original untouched on Office Common Share!)
    v1 = share / "lan_news_1.mp4"
    t1 = share / "lan_news_1.txt"
    v1.write_bytes(b"video-bytes-1")
    t1.write_text("ঢাকার সংবাদ", encoding="utf-8")
    b1 = ExportBundle(
        stem="lan_news_1",
        video=ValidatedFile(path=v1, kind="video", size_bytes=13, sha256="a" * 64),
        metadata_file=ValidatedFile(path=t1, kind="text", size_bytes=10, sha256=""),
        thumbnail_file=None,
    )
    dst_v, dst_m, _ = _ingest_bundle_to_processing(b1, proc, ingest_mode="copy")
    assert v1.exists() and t1.exists()  # Original untouched on share
    assert dst_v.exists() and dst_v.parent == proc
    assert dst_m is not None and dst_m.exists()
    assert dst_v.read_bytes() == b"video-bytes-1"

    # 2. Direct Mode (zero-copy — returns original share path directly)
    direct_v, direct_m, _ = _ingest_bundle_to_processing(b1, proc, ingest_mode="direct")
    assert direct_v == v1
    assert direct_m == t1

    # 3. Fast copy standalone check
    copied = fast_copy_file(v1, tmp_path / "extra" / "copied.mp4")
    assert copied.read_bytes() == b"video-bytes-1"


def test_folder_access_and_dashboard_lan_ui_elements(tmp_path: Path) -> None:
    (tmp_path / "sample.mp4").write_bytes(b"abc")
    report = probe_folder_access(tmp_path)
    assert report["exists"] is True
    assert report["readable"] is True
    assert report["writable"] is True
    assert report["file_count"] == 1

    html = STATIC_INDEX.read_text(encoding="utf-8")
    assert "innerHTML" not in html
    for elem_id in (
        "export-ingest-mode",
        "btn-test-export-root",
        "btn-toggle-lan-share",
        "lan-share-box",
        "btn-connect-lan-share",
        "export-autodel-copy",
    ):
        assert elem_id in html
