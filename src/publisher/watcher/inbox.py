"""Watchdog-based export bundle detector with file-stability & quarantine checks."""

from __future__ import annotations

import shutil
import time
from dataclasses import dataclass
from pathlib import Path

import structlog

from publisher.config import Settings
from publisher.security.validator import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_TEXT_EXTENSIONS,
    ALLOWED_VIDEO_EXTENSIONS,
    FileValidationError,
    ValidatedFile,
    validate_incoming_file,
)

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class ExportBundle:
    stem: str
    video: ValidatedFile
    metadata_file: ValidatedFile | None
    thumbnail_file: ValidatedFile | None


def wait_until_file_stable(path: Path, stability_seconds: float, max_wait: float = 60.0) -> bool:
    """Wait until a file stops growing (avoids reading half-exported videos)."""
    deadline = time.monotonic() + max_wait
    last_size = -1
    stable_since: float | None = None

    while time.monotonic() < deadline:
        if not path.exists():
            return False
        current_size = path.stat().st_size
        if current_size == last_size and current_size > 0:
            if stable_since is None:
                stable_since = time.monotonic()
            elif time.monotonic() - stable_since >= stability_seconds:
                return True
        else:
            last_size = current_size
            stable_since = None
        time.sleep(0.5)
    return False


def quarantine_file(file_path: Path, quarantine_dir: Path, reason: str) -> Path:
    """Move a rejected/suspicious file into quarantine without executing it."""
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    target = quarantine_dir / f"{int(time.time())}_{file_path.name}"
    shutil.move(str(file_path), str(target))
    logger.warning("file_quarantined", file=file_path.name, reason=reason, target=str(target))
    return target


def discover_ready_bundles(settings: Settings) -> list[ExportBundle]:
    """Scan inbox directory for complete, validated video export bundles."""
    settings.ensure_directories()
    bundles: list[ExportBundle] = []

    for entry in sorted(settings.inbox_dir.iterdir()):
        if not entry.is_file():
            continue
        if entry.suffix.lower() not in ALLOWED_VIDEO_EXTENSIONS:
            continue

        if not wait_until_file_stable(entry, settings.file_stability_seconds):
            logger.info("file_still_exporting_skipped", file=entry.name)
            continue

        try:
            validated_video = validate_incoming_file(
                entry,
                settings.inbox_dir,
                max_video_size_mb=settings.max_video_size_mb,
                max_image_size_mb=settings.max_image_size_mb,
                max_text_size_kb=settings.max_text_size_kb,
            )
        except FileValidationError as exc:
            quarantine_file(entry, settings.quarantine_dir, str(exc))
            continue

        stem = entry.stem
        metadata_file: ValidatedFile | None = None
        thumbnail_file: ValidatedFile | None = None

        for ext in ALLOWED_TEXT_EXTENSIONS:
            candidate = settings.inbox_dir / f"{stem}{ext}"
            if candidate.is_file():
                try:
                    metadata_file = validate_incoming_file(
                        candidate,
                        settings.inbox_dir,
                        max_text_size_kb=settings.max_text_size_kb,
                        verify_hash=False,
                    )
                except FileValidationError as exc:
                    quarantine_file(candidate, settings.quarantine_dir, str(exc))
                break

        for ext in ALLOWED_IMAGE_EXTENSIONS:
            candidate = settings.inbox_dir / f"{stem}{ext}"
            if candidate.is_file():
                try:
                    thumbnail_file = validate_incoming_file(
                        candidate,
                        settings.inbox_dir,
                        max_image_size_mb=settings.max_image_size_mb,
                        verify_hash=False,
                    )
                except FileValidationError as exc:
                    quarantine_file(candidate, settings.quarantine_dir, str(exc))
                break

        bundles.append(
            ExportBundle(
                stem=stem,
                video=validated_video,
                metadata_file=metadata_file,
                thumbnail_file=thumbnail_file,
            )
        )

    return bundles
