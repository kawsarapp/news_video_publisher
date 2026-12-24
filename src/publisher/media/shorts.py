"""16:9 -> 9:16 Auto Shorts / Reels vertical converter (head-safe blurred background)."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)


def convert_to_vertical_short(
    video_path: Path,
    output_path: Path,
    *,
    max_duration_seconds: int = 58,
    mode: str = "blur_pad",
) -> Path | None:
    """Convert a landscape video into 1080x1920 9:16 vertical clip for Shorts/Reels/TikTok.

    Default mode `blur_pad` preserves the full horizontal frame (NEVER chops heads or
    news lower-thirds!) over a smooth blurred background.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("ffmpeg_missing_shorts_skipped")
        return None

    output_path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "center_crop":
        vf = "scale=-2:1920,crop=1080:1920"
    else:
        vf = (
            "split[original][bg];"
            "[bg]scale=1080:1920:force_original_aspect_ratio=increase,"
            "crop=1080:1920,boxblur=24:6[blurred];"
            "[original]scale=1080:-2:force_original_aspect_ratio=decrease[fg];"
            "[blurred][fg]overlay=(W-w)/2:(H-h)/2"
        )

    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-t",
            str(max_duration_seconds),
            "-filter_complex" if ";" in vf else "-vf",
            vf,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "23",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(output_path),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )
    if proc.returncode != 0:
        logger.error("shorts_conversion_failed", video=video_path.name, error=proc.stderr[:250])
        return None

    logger.info("vertical_short_created", source=video_path.name, output=output_path.name)
    return output_path
