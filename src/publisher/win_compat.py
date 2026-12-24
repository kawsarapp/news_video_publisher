"""Cross-platform Windows compatibility helpers (LongPaths, WinError 32 retry, same-drive moves)."""

from __future__ import annotations

import os
import shutil
import sys
import time
from pathlib import Path

_WIN_LONG_PATH_THRESHOLD = 240


def win_long_path(path: Path, *, platform: str | None = None) -> Path:
    """Apply Windows `\\\\?\\` extended path prefix when absolute path approaches MAX_PATH (260).

    Prevents `[WinError 206]` / `FileNotFoundError` for long Bangla video titles on Windows
    while remaining a complete no-op on Linux and macOS.
    """
    plat = platform or sys.platform
    if plat != "win32":
        return path

    raw = str(path)
    if raw.startswith("\\\\?\\") or len(raw) < _WIN_LONG_PATH_THRESHOLD:
        return path

    if raw.startswith("\\\\"):
        # UNC share: \\server\share\... -> \\?\UNC\server\share\...
        return Path("\\\\?\\UNC\\" + raw.lstrip("\\"))
    return Path("\\\\?\\" + raw)


def fast_move_file(
    src: Path,
    dst: Path,
    *,
    retries: int = 5,
    delay_seconds: float = 0.6,
) -> Path:
    """Move a file safely with Windows `[WinError 32]` lock-retry and MAX_PATH protection."""
    src_eff = win_long_path(src)
    dst_eff = win_long_path(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)

    last_exc: OSError | None = None
    for attempt in range(retries):
        try:
            # Prefer atomic os.replace when on the same filesystem/drive (0.01s for 15 GB videos!)
            try:
                os.replace(str(src_eff), str(dst_eff))
            except OSError:
                shutil.move(str(src_eff), str(dst_eff))
            return dst
        except PermissionError as exc:
            last_exc = exc
            if attempt < retries - 1:
                time.sleep(delay_seconds)
    if last_exc is not None:
        raise last_exc
    return dst


def is_different_windows_drive(path_a: Path, path_b: Path) -> bool:
    """Return True if both paths have explicit Windows drive letters and they differ (e.g. C: vs D:)."""
    drive_a = path_a.drive.upper()
    drive_b = path_b.drive.upper()
    return bool(drive_a and drive_b and drive_a != drive_b)
