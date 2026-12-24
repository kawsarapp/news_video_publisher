"""GPU-accelerated smart video optimizer (NVIDIA NVENC -> Intel VAAPI -> fast CPU).

Shrinks oversized 10-15 GB raw exports down to broadcast-grade YouTube/Facebook
bitrates (~18-22 Mbps H.264) for 5-6x faster uploads while leaving already-small
videos completely untouched (zero unnecessary re-encoding).
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import structlog

logger = structlog.get_logger(__name__)


def detect_hardware_encoder() -> str:
    """Detect best available hardware H.264 encoder on Linux, WSL2, or Windows."""
    if shutil.which("nvidia-smi"):
        return "h264_nvenc"
    if Path("/dev/dri/renderD128").exists():
        return "h264_vaapi"
    return "libx264"


def optimize_video_for_upload(
    video_path: Path,
    output_path: Path,
    *,
    min_size_mb: int = 500,
    target_bitrate: str = "18M",
    max_bitrate: str = "24M",
) -> Path:
    """Optimize oversized videos using GPU hardware encoding; skip smaller files."""
    size_mb = video_path.stat().st_size / (1024 * 1024)
    if size_mb < min_size_mb:
        logger.debug("gpu_optimize_skipped_small_file", file=video_path.name, size_mb=round(size_mb, 1))
        return video_path

    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return video_path

    encoder = detect_hardware_encoder()
    output_path.parent.mkdir(parents=True, exist_ok=True)

    if encoder == "h264_nvenc":
        cmd = [
            ffmpeg,
            "-y",
            "-hwaccel",
            "cuda",
            "-i",
            str(video_path),
            "-c:v",
            "h264_nvenc",
            "-preset",
            "p4",
            "-b:v",
            target_bitrate,
            "-maxrate",
            max_bitrate,
            "-bufsize",
            "36M",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    elif encoder == "h264_vaapi":
        cmd = [
            ffmpeg,
            "-y",
            "-vaapi_device",
            "/dev/dri/renderD128",
            "-i",
            str(video_path),
            "-vf",
            "format=nv12,hwupload",
            "-c:v",
            "h264_vaapi",
            "-b:v",
            target_bitrate,
            "-maxrate",
            max_bitrate,
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]
    else:
        cmd = [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "21",
            "-maxrate",
            max_bitrate,
            "-bufsize",
            "36M",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=1800,
        check=False,
    )
    if proc.returncode != 0 or not output_path.is_file():
        logger.warning(
            "gpu_optimize_failed_using_original",
            encoder=encoder,
            error=proc.stderr.strip()[:220],
        )
        return video_path

    new_mb = output_path.stat().st_size / (1024 * 1024)
    if new_mb >= size_mb:
        output_path.unlink(missing_ok=True)
        return video_path

    logger.info(
        "gpu_optimize_succeeded",
        encoder=encoder,
        before_mb=round(size_mb, 1),
        after_mb=round(new_mb, 1),
    )
    return output_path
