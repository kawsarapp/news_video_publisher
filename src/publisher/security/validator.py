"""Strict file validation for incoming editor export bundles.

Blocks path traversal, disallowed extensions, spoofed binary files (magic-byte check),
and oversized payloads before anything reaches AI or upload workers.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path

ALLOWED_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".mkv"})
ALLOWED_IMAGE_EXTENSIONS = frozenset({".jpg", ".jpeg", ".png", ".webp"})
ALLOWED_TEXT_EXTENSIONS = frozenset({".txt", ".json"})


class FileValidationError(ValueError):
    """Raised when an incoming file fails security validation."""


@dataclass(frozen=True, slots=True)
class ValidatedFile:
    path: Path
    kind: str  # "video" | "image" | "text"
    size_bytes: int
    sha256: str


def ensure_within_directory(file_path: Path, allowed_root: Path) -> Path:
    """Resolve symlinks and reject any path escaping `allowed_root`."""
    root_resolved = allowed_root.resolve()
    file_resolved = file_path.resolve()
    try:
        file_resolved.relative_to(root_resolved)
    except ValueError as exc:
        raise FileValidationError(
            f"Path traversal blocked: {file_path.name} escapes {allowed_root}"
        ) from exc
    return file_resolved


def compute_sha256(file_path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute SHA-256 digest in streaming chunks (safe for multi-GB videos)."""
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def _detect_magic_kind(header: bytes) -> str | None:
    """Lightweight magic-byte signature verification (no external dependencies)."""
    if len(header) >= 12 and header[4:8] == b"ftyp":
        return "video"  # MP4 / MOV ISO BMFF
    if header.startswith(b"\x1a\x45\xdf\xa3"):
        return "video"  # MKV / WebM EBML
    if header.startswith(b"\xff\xd8\xff"):
        return "image"  # JPEG
    if header.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image"  # PNG
    if len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return "image"  # WebP
    return None


def validate_incoming_file(
    file_path: Path,
    allowed_root: Path,
    *,
    max_video_size_mb: int = 2048,
    max_image_size_mb: int = 15,
    max_text_size_kb: int = 64,
    verify_hash: bool = True,
) -> ValidatedFile:
    """Validate an incoming file against path, extension, size, and magic-byte rules."""
    resolved = ensure_within_directory(file_path, allowed_root)
    if not resolved.is_file():
        raise FileValidationError(f"Not a regular file: {resolved.name}")

    ext = resolved.suffix.lower()
    size_bytes = resolved.stat().st_size
    if size_bytes == 0:
        raise FileValidationError(f"Empty file rejected: {resolved.name}")

    if ext in ALLOWED_VIDEO_EXTENSIONS:
        kind = "video"
        max_bytes = max_video_size_mb * 1024 * 1024
    elif ext in ALLOWED_IMAGE_EXTENSIONS:
        kind = "image"
        max_bytes = max_image_size_mb * 1024 * 1024
    elif ext in ALLOWED_TEXT_EXTENSIONS:
        kind = "text"
        max_bytes = max_text_size_kb * 1024
    else:
        raise FileValidationError(f"Disallowed file extension '{ext}': {resolved.name}")

    if size_bytes > max_bytes:
        raise FileValidationError(
            f"File exceeds size limit ({size_bytes} > {max_bytes} bytes): {resolved.name}"
        )

    with resolved.open("rb") as handle:
        header = handle.read(64)

    if kind in {"video", "image"}:
        detected = _detect_magic_kind(header)
        if detected != kind:
            raise FileValidationError(
                f"Magic-byte mismatch for {resolved.name}: expected {kind}, got {detected}"
            )
    else:
        if b"\x00" in header:
            raise FileValidationError(f"Binary null byte detected in text file: {resolved.name}")

    sha256 = compute_sha256(resolved) if verify_hash else ""
    return ValidatedFile(path=resolved, kind=kind, size_bytes=size_bytes, sha256=sha256)
