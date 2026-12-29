"""1-Click Emergency Unlist / Private / Takedown across YouTube & Facebook (#3)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Literal

import httpx
import structlog

from publisher.config import Settings
from publisher.db.models import ConnectedAccount, Platform, PlatformUpload
from publisher.uploaders.youtube import YouTubeUploader

logger = structlog.get_logger(__name__)

TakedownMode = Literal["private", "unlisted", "delete"]


async def takedown_youtube_video(
    access_token: str,
    video_id: str,
    *,
    mode: TakedownMode = "private",
) -> dict[str, Any]:
    """Immediately set a published YouTube video to private/unlisted or delete it."""
    headers = {"Authorization": f"Bearer {access_token}"}
    async with httpx.AsyncClient(timeout=25.0) as client:
        if mode == "delete":
            resp = await client.delete(
                "https://www.googleapis.com/youtube/v3/videos",
                params={"id": video_id},
                headers=headers,
            )
            resp.raise_for_status()
            return {"platform": "youtube", "video_id": video_id, "action": "deleted", "ok": True}

        resp = await client.put(
            "https://www.googleapis.com/youtube/v3/videos",
            params={"part": "status"},
            headers={**headers, "Content-Type": "application/json"},
            json={"id": video_id, "status": {"privacyStatus": mode}},
        )
        resp.raise_for_status()
        return {"platform": "youtube", "video_id": video_id, "action": mode, "ok": True}


async def takedown_facebook_video(
    page_access_token: str,
    video_id: str,
    *,
    mode: TakedownMode = "private",
) -> dict[str, Any]:
    """Immediately unpublish (`published=false`) or delete a Facebook Page video."""
    url = f"https://graph.facebook.com/v21.0/{video_id}"
    async with httpx.AsyncClient(timeout=25.0) as client:
        if mode == "delete":
            resp = await client.delete(url, params={"access_token": page_access_token})
            resp.raise_for_status()
            return {"platform": "facebook", "video_id": video_id, "action": "deleted", "ok": True}

        resp = await client.post(
            url,
            data={"published": "false", "access_token": page_access_token},
        )
        resp.raise_for_status()
        return {"platform": "facebook", "video_id": video_id, "action": "unpublished", "ok": True}


async def execute_job_takedown(
    *,
    uploads: list[PlatformUpload],
    accounts: list[ConnectedAccount],
    settings: Settings,
    mode: TakedownMode = "private",
) -> list[dict[str, Any]]:
    """Execute emergency unlist/private/delete across all real uploads of a VideoJob."""
    results: list[dict[str, Any]] = []
    yt_accounts = [a for a in accounts if a.platform == Platform.YOUTUBE and a.credentials_path]
    fb_accounts = [a for a in accounts if a.platform == Platform.FACEBOOK and a.credentials_path]

    for upload in uploads:
        rid = (upload.remote_id or "").strip()
        if not rid or rid.startswith(("dryrun_", "dryrun-")):
            results.append(
                {
                    "platform": upload.platform.value,
                    "video_id": rid or "none",
                    "action": "skipped_dry_run",
                    "ok": True,
                }
            )
            continue

        if upload.platform == Platform.YOUTUBE:
            token_files: list[Path] = [Path(a.credentials_path) for a in yt_accounts if Path(a.credentials_path).is_file()]
            if settings.youtube_token_path and Path(settings.youtube_token_path).is_file():
                token_files.append(Path(settings.youtube_token_path))
            secret_path = Path(settings.youtube_client_secret_path or "secrets/youtube_client_secret.json")

            done = False
            last_err = "No valid YouTube OAuth token available"
            for tok_file in token_files:
                try:
                    helper = YouTubeUploader(client_secret_path=secret_path, token_path=tok_file)
                    access_token = await helper.get_access_token()
                    res = await takedown_youtube_video(access_token, rid, mode=mode)
                    results.append(res)
                    done = True
                    break
                except (httpx.HTTPError, OSError, KeyError, ValueError, TypeError) as exc:
                    last_err = str(exc)[:220]
            if not done:
                results.append(
                    {"platform": "youtube", "video_id": rid, "ok": False, "error": last_err}
                )

        elif upload.platform == Platform.FACEBOOK:
            tokens: list[str] = []
            for acct in fb_accounts:
                p = Path(acct.credentials_path)
                if p.is_file():
                    try:
                        data = json.loads(p.read_text(encoding="utf-8"))
                        if data.get("page_access_token"):
                            tokens.append(str(data["page_access_token"]))
                    except (OSError, ValueError):
                        pass
            if settings.facebook_page_access_token:
                tokens.append(settings.facebook_page_access_token)

            done = False
            last_err = "No valid Facebook Page Access Token available"
            for tok in tokens:
                try:
                    res = await takedown_facebook_video(tok, rid, mode=mode)
                    results.append(res)
                    done = True
                    break
                except httpx.HTTPError as exc:
                    last_err = str(exc)[:220]
            if not done:
                results.append(
                    {"platform": "facebook", "video_id": rid, "ok": False, "error": last_err}
                )
        else:
            results.append(
                {
                    "platform": upload.platform.value,
                    "video_id": rid,
                    "ok": False,
                    "error": f"Automated takedown not supported for {upload.platform.value}",
                }
            )

    logger.warning("emergency_takedown_executed", mode=mode, results=results)
    return results
