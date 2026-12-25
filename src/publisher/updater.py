"""Dashboard 1-Click Auto-Update Checker & Safe Updater (#6)."""

from __future__ import annotations

import re
import sys
import time
from pathlib import Path
from typing import Any

import httpx
import structlog

from publisher import __version__
from publisher.win_compat import run_subprocess_safe

logger = structlog.get_logger(__name__)

GITHUB_LATEST_RELEASE_URL = (
    "https://api.github.com/repos/kawsarapp/news_video_publisher/releases/latest"
)
_CACHE_TTL_SECONDS = 6 * 3600
_UPDATE_CACHE: dict[str, Any] = {"ts": 0.0, "data": None}
_SEMVER_RE = re.compile(r"(\d+)\.(\d+)\.(\d+)")


def parse_semver(version_str: str) -> tuple[int, int, int]:
    """Parse a semantic version string like 'v1.4.0' or '1.3.1' into a 3-tuple."""
    m = _SEMVER_RE.search(version_str or "")
    if not m:
        return (0, 0, 0)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def is_newer_version(current: str, latest: str) -> bool:
    return parse_semver(latest) > parse_semver(current)


async def check_for_updates(*, force: bool = False) -> dict[str, Any]:
    """Check GitHub Releases for a newer version (cached 6h, graceful offline fallback)."""
    now = time.monotonic()
    if (
        not force
        and _UPDATE_CACHE["data"] is not None
        and (now - float(_UPDATE_CACHE["ts"])) < _CACHE_TTL_SECONDS
    ):
        return dict(_UPDATE_CACHE["data"])

    base_result: dict[str, Any] = {
        "current_version": __version__,
        "latest_version": __version__,
        "update_available": False,
        "release_url": "https://github.com/kawsarapp/news_video_publisher/releases",
        "windows_exe_url": "",
        "windows_zip_url": "",
        "os": "Windows" if sys.platform == "win32" else "Linux",
        "checked_ok": False,
    }

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(
                GITHUB_LATEST_RELEASE_URL,
                headers={"Accept": "application/vnd.github+json", "User-Agent": "nvp-updater"},
            )
            resp.raise_for_status()
            body = resp.json()

        tag = str(body.get("tag_name") or "").strip()
        latest = tag.lstrip("v") or __version__
        assets = body.get("assets") or []
        exe_url = ""
        zip_url = ""
        for asset in assets:
            name = str(asset.get("name") or "")
            dl = str(asset.get("browser_download_url") or "")
            if name.lower().endswith(".exe") and dl:
                exe_url = dl
            elif name.lower().endswith(".zip") and dl:
                zip_url = dl

        base_result.update(
            {
                "latest_version": latest,
                "update_available": is_newer_version(__version__, latest),
                "release_url": str(body.get("html_url") or base_result["release_url"]),
                "windows_exe_url": exe_url,
                "windows_zip_url": zip_url,
                "release_name": str(body.get("name") or tag),
                "checked_ok": True,
            }
        )
        _UPDATE_CACHE["ts"] = now
        _UPDATE_CACHE["data"] = dict(base_result)
    except (httpx.HTTPError, ValueError, OSError) as exc:
        logger.debug("update_check_skipped", error=str(exc))

    return base_result


def apply_git_update(project_root: Path) -> dict[str, Any]:
    """Safely fast-forward update a git-cloned installation (Linux or Windows source)."""
    if not (project_root / ".git").exists():
        return {
            "ok": False,
            "message": "Not a git checkout — download the latest Windows .exe installer from Releases.",
        }
    proc = run_subprocess_safe(["git", "pull", "--ff-only"], cwd=project_root, timeout=60)
    if proc.returncode != 0:
        return {
            "ok": False,
            "message": f"git pull failed: {(proc.stderr or proc.stdout).strip()[:240]}",
        }
    return {
        "ok": True,
        "message": (proc.stdout or "Updated cleanly! Restart services to apply.").strip()[:240],
    }
