"""Auto Thumbnail Generator — picks sharpest non-blank frame via ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from pathlib import Path

import structlog

from publisher.security.media_probe import probe_video_quality

logger = structlog.get_logger(__name__)


def generate_auto_thumbnail(
    video_path: Path,
    output_path: Path,
    *,
    sample_count: int = 5,
) -> Path | None:
    """Sample candidate frames across the video and select the sharpest/richest frame.

    Uses JPEG encoded byte size at fixed quality (`-q:v 3`) as a fast, dependency-free
    sharpness & visual-detail proxy (blurry/black frames compress much smaller).
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        logger.warning("ffmpeg_missing_thumbnail_skipped")
        return None

    report = probe_video_quality(video_path, min_duration_seconds=0.1)
    duration = max(report.duration_seconds, 1.0)
    # Sample between 15% and 80% of duration to avoid intro/outro black fades
    timestamps = [
        round(duration * (0.15 + (0.65 * i / max(1, sample_count - 1))), 2)
        for i in range(sample_count)
    ]

    best_file: Path | None = None
    best_size = -1

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        for idx, ts in enumerate(timestamps):
            cand = tmp_dir / f"frame_{idx}.jpg"
            proc = subprocess.run(
                [
                    ffmpeg,
                    "-y",
                    "-ss",
                    str(ts),
                    "-i",
                    str(video_path),
                    "-vframes",
                    "1",
                    "-q:v",
                    "3",
                    "-vf",
                    "scale=1280:-2",
                    str(cand),
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if proc.returncode == 0 and cand.is_file():
                size = cand.stat().st_size
                if size > best_size:
                    best_size = size
                    best_file = cand

        if best_file is None:
            return None

        output_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(best_file, output_path)
        logger.info(
            "auto_thumbnail_generated",
            video=video_path.name,
            output=output_path.name,
            bytes=best_size,
        )
        return output_path
