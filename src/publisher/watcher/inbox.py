"""Watchdog-based export bundle detector with stability, ffprobe quality, priority & routing."""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path

import structlog

from publisher.config import Settings
from publisher.network_share import SeenFilesCache, is_network_share_path
from publisher.security.media_probe import MediaQualityError, probe_video_quality
from publisher.security.validator import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_TEXT_EXTENSIONS,
    ALLOWED_VIDEO_EXTENSIONS,
    FileValidationError,
    ValidatedFile,
    validate_incoming_file,
)
from publisher.win_compat import fast_move_file

logger = structlog.get_logger(__name__)

HIGH_PRIORITY_PREFIXES = ("breaking_", "urgent_", "live_", "flash_")


@dataclass(frozen=True, slots=True)
class ExportBundle:
    stem: str
    video: ValidatedFile
    metadata_file: ValidatedFile | None
    thumbnail_file: ValidatedFile | None
    priority: int = 0
    route_tag: str = "all"


def detect_priority_and_route(video_path: Path, inbox_root: Path) -> tuple[int, str]:
    """Derive Breaking News priority and smart channel route tag from folder/filename."""
    parent = video_path.parent.resolve()
    root = inbox_root.resolve()
    route_tag = parent.name.lower() if parent != root else "all"
    lower_name = video_path.name.lower()
    is_urgent = route_tag in {"breaking", "urgent"} or lower_name.startswith(HIGH_PRIORITY_PREFIXES)
    return (10 if is_urgent else 0), route_tag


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
    fast_move_file(file_path, target, retries=4, delay_seconds=0.5)
    logger.warning("file_quarantined", file=file_path.name, reason=reason, target=str(target))
    return target


def _iter_inbox_video_candidates(inbox_dir: Path) -> list[Path]:
    """Return video files in inbox root and 1-level route subfolders (e.g. inbox/sports/)."""
    candidates: list[Path] = []
    try:
        entries = sorted(inbox_dir.iterdir())
    except OSError as exc:
        logger.error("inbox_iterdir_failed", inbox=str(inbox_dir), error=str(exc))
        return []
    for entry in entries:
        try:
            if entry.is_file() and entry.suffix.lower() in ALLOWED_VIDEO_EXTENSIONS:
                candidates.append(entry)
            elif entry.is_dir() and not entry.name.startswith("."):
                for sub in sorted(entry.iterdir()):
                    if sub.is_file() and sub.suffix.lower() in ALLOWED_VIDEO_EXTENSIONS:
                        candidates.append(sub)
        except OSError:
            continue
    return candidates


def discover_ready_bundles(
    settings: Settings,
    *,
    seen_cache: SeenFilesCache | None = None,
) -> list[ExportBundle]:
    """Scan inbox (and route subfolders) for validated, quality-checked export bundles.

    Breaking/urgent videos are sorted first so they jump ahead in the queue.
    In `copy` or `direct` mode (Office LAN Common Share), unchanged already-seen files
    are skipped immediately with ZERO network reads, and read-only shares are never mutated.
    """
    settings.ensure_directories()
    bundles: list[ExportBundle] = []

    is_net_share = is_network_share_path(settings.inbox_dir)
    read_only_ingest = settings.inbox_ingest_mode in {"copy", "direct"}
    stability_sec = (
        max(settings.file_stability_seconds, settings.network_share_stability_seconds)
        if is_net_share
        else settings.file_stability_seconds
    )

    for entry in _iter_inbox_video_candidates(settings.inbox_dir):
        if read_only_ingest and seen_cache is not None and seen_cache.is_seen(entry):
            continue

        if not wait_until_file_stable(entry, stability_sec):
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
            probe_video_quality(validated_video.path)
        except (FileValidationError, MediaQualityError) as exc:
            if read_only_ingest:
                # Never mutate/delete files on an Office Common Share in copy/direct mode
                logger.warning("share_file_rejected_skipped", file=entry.name, reason=str(exc))
                if seen_cache is not None:
                    seen_cache.mark_seen(entry)
            else:
                quarantine_file(entry, settings.quarantine_dir, str(exc))
            continue

        stem = entry.stem
        parent_dir = entry.parent
        metadata_file: ValidatedFile | None = None
        thumbnail_file: ValidatedFile | None = None

        for ext in ALLOWED_TEXT_EXTENSIONS:
            candidate = parent_dir / f"{stem}{ext}"
            if candidate.is_file():
                try:
                    metadata_file = validate_incoming_file(
                        candidate,
                        settings.inbox_dir,
                        max_text_size_kb=settings.max_text_size_kb,
                        verify_hash=False,
                    )
                except FileValidationError as exc:
                    if not read_only_ingest:
                        quarantine_file(candidate, settings.quarantine_dir, str(exc))
                break

        for ext in ALLOWED_IMAGE_EXTENSIONS:
            candidate = parent_dir / f"{stem}{ext}"
            if candidate.is_file():
                try:
                    thumbnail_file = validate_incoming_file(
                        candidate,
                        settings.inbox_dir,
                        max_image_size_mb=settings.max_image_size_mb,
                        verify_hash=False,
                    )
                except FileValidationError as exc:
                    if not read_only_ingest:
                        quarantine_file(candidate, settings.quarantine_dir, str(exc))
                break

        priority, route_tag = detect_priority_and_route(validated_video.path, settings.inbox_dir)
        bundles.append(
            ExportBundle(
                stem=stem,
                video=validated_video,
                metadata_file=metadata_file,
                thumbnail_file=thumbnail_file,
                priority=priority,
                route_tag=route_tag,
            )
        )

    # Sort Breaking News (priority=10) ahead of normal videos (priority=0)
    bundles.sort(key=lambda b: (-b.priority, b.stem))
    return bundles
