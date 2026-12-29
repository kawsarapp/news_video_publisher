"""Per-channel corner logo watermark / broadcast bug overlay via ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)

CORNER_POSITIONS = {
    "top_right": "W-w-28:28",
    "top_left": "28:28",
    "bottom_right": "W-w-28:H-h-28",
    "bottom_left": "28:H-h-28",
}


def apply_channel_watermark(
    video_path: Path,
    logo_path: Path,
    output_path: Path,
    *,
    corner: str = "top_right",
    logo_width: int = 160,
) -> Path:
    """Burn a channel-specific transparent PNG logo onto a corner of the video."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or not logo_path.is_file():
        return video_path

    pos = CORNER_POSITIONS.get(corner, CORNER_POSITIONS["top_right"])
    output_path.parent.mkdir(parents=True, exist_ok=True)
    vf = f"[1:v]scale={logo_width}:-1[logo];[0:v][logo]overlay={pos}"

    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-i",
            str(logo_path),
            "-filter_complex",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=900,
        check=False,
    )
    if proc.returncode != 0 or not output_path.is_file():
        logger.warning("watermark_failed_using_original", error=proc.stderr.strip()[:200])
        return video_path
    logger.info("channel_watermark_applied", logo=logo_path.name, corner=corner)
    return output_path
