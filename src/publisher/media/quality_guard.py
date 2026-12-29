"""Pre-Upload Broadcast Quality Guard (#2): Silent Audio, Black/Frozen Frame & -14 LUFS Loudness.

Runs cleanly on both Windows and Linux with zero flashing CMD windows (`run_subprocess_safe`).
"""

from __future__ import annotations

import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path

import structlog

from publisher.security.media_probe import probe_video_quality
from publisher.win_compat import run_subprocess_safe

logger = structlog.get_logger(__name__)

_SILENCE_DUR_RE = re.compile(r"silence_duration:\s*([0-9.]+)")
_BLACK_DUR_RE = re.compile(r"black_duration:\s*([0-9.]+)")
_FREEZE_DUR_RE = re.compile(r"freeze_duration:\s*([0-9.]+)")


@dataclass(frozen=True, slots=True)
class QualityGuardReport:
    passed: bool
    duration_seconds: float
    silent_seconds: float
    silent_ratio: float
    max_black_seconds: float
    max_freeze_seconds: float
    issues: list[str] = field(default_factory=list)


def parse_ffmpeg_quality_stderr(
    stderr_text: str,
    *,
    duration_seconds: float,
    max_silent_ratio: float = 0.90,
    max_black_sec: float = 5.0,
    max_freeze_sec: float = 6.0,
) -> QualityGuardReport:
    """Parse ffmpeg silencedetect/blackdetect/freezedetect stderr output into a structured report."""
    silent_total = sum(float(m.group(1)) for m in _SILENCE_DUR_RE.finditer(stderr_text))
    black_durs = [float(m.group(1)) for m in _BLACK_DUR_RE.finditer(stderr_text)]
    freeze_durs = [float(m.group(1)) for m in _FREEZE_DUR_RE.finditer(stderr_text)]

    max_black = max(black_durs) if black_durs else 0.0
    max_freeze = max(freeze_durs) if freeze_durs else 0.0
    dur = max(duration_seconds, 0.1)
    silent_ratio = min(1.0, round(silent_total / dur, 3))

    issues: list[str] = []
    if duration_seconds >= 4.0 and silent_ratio >= max_silent_ratio:
        issues.append(f"Audio is {int(silent_ratio * 100)}% silent/muted")
    if max_black >= max_black_sec:
        issues.append(f"Black screen segment detected ({max_black:.1f}s)")
    if max_freeze >= max_freeze_sec:
        issues.append(f"Frozen video frame detected ({max_freeze:.1f}s)")

    return QualityGuardReport(
        passed=len(issues) == 0,
        duration_seconds=round(duration_seconds, 2),
        silent_seconds=round(silent_total, 2),
        silent_ratio=silent_ratio,
        max_black_seconds=round(max_black, 2),
        max_freeze_seconds=round(max_freeze, 2),
        issues=issues,
    )


def analyze_broadcast_quality(
    video_path: Path,
    *,
    max_scan_seconds: int = 90,
    max_silent_ratio: float = 0.90,
    max_black_sec: float = 5.0,
    max_freeze_sec: float = 6.0,
) -> QualityGuardReport:
    """Inspect a video for silent audio, black frames, or frozen renders via ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return QualityGuardReport(
            passed=True,
            duration_seconds=0.0,
            silent_seconds=0.0,
            silent_ratio=0.0,
            max_black_seconds=0.0,
            max_freeze_seconds=0.0,
            issues=[],
        )

    probe = probe_video_quality(video_path, min_duration_seconds=0.1)
    scan_dur = min(probe.duration_seconds, float(max_scan_seconds))
    cmd = [
        ffmpeg,
        "-hide_banner",
        "-nostats",
        "-t",
        str(max_scan_seconds),
        "-i",
        str(video_path),
        "-vf",
        "blackdetect=d=2.5:pix_th=0.10,freezedetect=n=-60dB:d=4.0",
        "-af",
        "silencedetect=noise=-50dB:d=2.0",
        "-f",
        "null",
        "-",
    ]
    proc = run_subprocess_safe(cmd, timeout=90)
    report = parse_ffmpeg_quality_stderr(
        proc.stderr or "",
        duration_seconds=scan_dur,
        max_silent_ratio=max_silent_ratio,
        max_black_sec=max_black_sec,
        max_freeze_sec=max_freeze_sec,
    )
    if not probe.has_audio and probe.duration_seconds >= 4.0:
        issues = [*report.issues, "Video has no audio track"]
        return QualityGuardReport(
            passed=False,
            duration_seconds=report.duration_seconds,
            silent_seconds=report.duration_seconds,
            silent_ratio=1.0,
            max_black_seconds=report.max_black_seconds,
            max_freeze_seconds=report.max_freeze_seconds,
            issues=issues,
        )
    return report


def normalize_broadcast_loudness(
    video_path: Path,
    output_path: Path,
    *,
    target_lufs: float = -14.0,
) -> Path:
    """Normalize audio to YouTube/Facebook broadcast loudness (-14 LUFS) with `-c:v copy` (fast)."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return video_path

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg,
        "-y",
        "-i",
        str(video_path),
        "-c:v",
        "copy",
        "-af",
        f"loudnorm=I={target_lufs}:TP=-1.5:LRA=11",
        "-c:a",
        "aac",
        "-b:a",
        "192k",
        "-movflags",
        "+faststart",
        str(output_path),
    ]
    proc = run_subprocess_safe(cmd, timeout=600)
    if proc.returncode != 0 or not output_path.is_file():
        logger.warning("loudness_normalize_failed_using_original", error=(proc.stderr or "")[:200])
        return video_path
    logger.info("loudness_normalized", file=video_path.name, target_lufs=target_lufs)
    return output_path
