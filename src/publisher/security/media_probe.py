"""Pre-upload video quality & audio integrity gate powered by ffprobe.

Rejects corrupt files, zero-duration exports, missing video streams, or silent/broken
exports BEFORE wasting YouTube/Facebook API quota.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path


class MediaQualityError(ValueError):
    """Raised when a video fails pre-upload technical quality checks."""


@dataclass(frozen=True, slots=True)
class MediaProbeReport:
    duration_seconds: float
    width: int
    height: int
    has_audio: bool
    video_codec: str
    is_vertical: bool


def probe_video_quality(
    video_path: Path,
    *,
    min_duration_seconds: float = 0.5,
    require_audio: bool = False,
) -> MediaProbeReport:
    """Inspect video streams using ffprobe (gracefully skipped if ffprobe not installed)."""
    ffprobe_bin = shutil.which("ffprobe")
    if not ffprobe_bin:
        return MediaProbeReport(
            duration_seconds=0.0,
            width=0,
            height=0,
            has_audio=True,
            video_codec="unknown",
            is_vertical=False,
        )

    proc = subprocess.run(
        [
            ffprobe_bin,
            "-v",
            "error",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
        check=False,
    )
    if proc.returncode != 0:
        raise MediaQualityError(
            f"Corrupt or unreadable video ({video_path.name}): {proc.stderr.strip()[:200]}"
        )

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MediaQualityError(f"Invalid ffprobe output for {video_path.name}") from exc

    streams = data.get("streams", [])
    video_stream = next((s for s in streams if s.get("codec_type") == "video"), None)
    if video_stream is None:
        raise MediaQualityError(f"No video stream found in {video_path.name}")

    has_audio = any(s.get("codec_type") == "audio" for s in streams)
    if require_audio and not has_audio:
        raise MediaQualityError(f"Missing audio track in {video_path.name}")

    fmt = data.get("format", {})
    try:
        duration = float(fmt.get("duration") or video_stream.get("duration") or 0.0)
    except (TypeError, ValueError):
        duration = 0.0

    if duration < min_duration_seconds:
        raise MediaQualityError(
            f"Video too short ({duration:.2f}s < {min_duration_seconds}s): {video_path.name}"
        )

    width = int(video_stream.get("width") or 0)
    height = int(video_stream.get("height") or 0)
    codec = str(video_stream.get("codec_name") or "unknown")
    return MediaProbeReport(
        duration_seconds=round(duration, 2),
        width=width,
        height=height,
        has_audio=has_audio,
        video_codec=codec,
        is_vertical=height > width > 0,
    )
