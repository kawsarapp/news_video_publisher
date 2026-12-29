"""Tests for strict file validation security gates."""

from __future__ import annotations

from pathlib import Path

import pytest

from publisher.security.validator import (
    FileValidationError,
    ensure_within_directory,
    validate_incoming_file,
)


def test_valid_mp4_header_passes(tmp_path: Path) -> None:
    video = tmp_path / "news_001.mp4"
    # Minimal ISO BMFF MP4 magic header
    video.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom")

    result = validate_incoming_file(video, tmp_path)
    assert result.kind == "video"
    assert len(result.sha256) == 64


def test_spoofed_exe_as_mp4_rejected(tmp_path: Path) -> None:
    fake_video = tmp_path / "malware.mp4"
    fake_video.write_bytes(b"MZ\x90\x00\x03\x00\x00\x00spoofed-executable")

    with pytest.raises(FileValidationError, match="Magic-byte mismatch"):
        validate_incoming_file(fake_video, tmp_path)


def test_disallowed_extension_rejected(tmp_path: Path) -> None:
    script = tmp_path / "payload.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")

    with pytest.raises(FileValidationError, match="Disallowed file extension"):
        validate_incoming_file(script, tmp_path)


def test_empty_file_rejected(tmp_path: Path) -> None:
    empty = tmp_path / "empty.txt"
    empty.write_bytes(b"")

    with pytest.raises(FileValidationError, match="Empty file"):
        validate_incoming_file(empty, tmp_path)


def test_null_byte_in_text_rejected(tmp_path: Path) -> None:
    bad_txt = tmp_path / "bad.txt"
    bad_txt.write_bytes(b"hello\x00world")

    with pytest.raises(FileValidationError, match="Binary null byte"):
        validate_incoming_file(bad_txt, tmp_path)


def test_path_traversal_blocked(tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    outside = tmp_path / "secret.txt"
    outside.write_text("secret", encoding="utf-8")

    with pytest.raises(FileValidationError, match="Path traversal blocked"):
        ensure_within_directory(inbox / ".." / "secret.txt", inbox)
