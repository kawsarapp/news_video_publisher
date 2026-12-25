"""YouTube Auto-Create Missing Playlists & Category Auto-Mapper (#4)."""

from __future__ import annotations

from typing import Any

import httpx
import structlog

logger = structlog.get_logger(__name__)

YOUTUBE_PLAYLISTS_URL = "https://www.googleapis.com/youtube/v3/playlists"

# Default newsroom category key -> YouTube Playlist Title
CATEGORY_PLAYLIST_TITLES: dict[str, str] = {
    "breaking_news": "Breaking News | ব্রেকিং নিউজ",
    "politics": "Politics & National | রাজনীতি ও জাতীয়",
    "economy": "Economy & Business | অর্থনীতি ও ব্যবসা",
    "sports": "Sports | খেলাধুলা",
    "international": "International | আন্তর্জাতিক",
    "technology": "Technology & Science | প্রযুক্তি",
    "entertainment": "Entertainment | বিনোদন",
    "general_news": "Latest News | সর্বশেষ সংবাদ",
}


async def fetch_channel_playlists(access_token: str) -> dict[str, str]:
    """Return `{normalized_title: playlist_id}` for all playlists on the connected channel."""
    headers = {"Authorization": f"Bearer {access_token}"}
    result: dict[str, str] = {}
    page_token: str | None = None

    async with httpx.AsyncClient(timeout=25.0) as client:
        for _ in range(5):
            params: dict[str, Any] = {
                "part": "snippet",
                "mine": "true",
                "maxResults": 50,
            }
            if page_token:
                params["pageToken"] = page_token
            resp = await client.get(YOUTUBE_PLAYLISTS_URL, params=params, headers=headers)
            resp.raise_for_status()
            data = resp.json()
            for item in data.get("items", []):
                title = str(item.get("snippet", {}).get("title") or "").strip().lower()
                pid = str(item.get("id") or "").strip()
                if title and pid:
                    result[title] = pid
            page_token = data.get("nextPageToken")
            if not page_token:
                break
    return result


async def create_youtube_playlist(
    access_token: str,
    *,
    title: str,
    description: str = "Auto-organized newsroom playlist.",
    privacy_status: str = "public",
) -> str:
    """Create a new YouTube playlist and return its playlist ID."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    body = {
        "snippet": {"title": title[:140], "description": description[:4000]},
        "status": {"privacyStatus": privacy_status},
    }
    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await client.post(
            YOUTUBE_PLAYLISTS_URL,
            params={"part": "snippet,status"},
            headers=headers,
            json=body,
        )
        resp.raise_for_status()
        pid = str(resp.json()["id"])
    logger.info("youtube_playlist_created", title=title, playlist_id=pid)
    return pid


async def ensure_channel_playlists(
    access_token: str,
    existing_map: dict[str, str] | None = None,
    *,
    categories: dict[str, str] | None = None,
    create_missing: bool = True,
) -> tuple[dict[str, str], list[str]]:
    """Sync existing channel playlists & optionally create any missing category playlists.

    Returns `(updated_playlist_map, newly_created_titles)`.
    """
    mapping = dict(existing_map or {})
    targets = categories or CATEGORY_PLAYLIST_TITLES
    remote_by_title = await fetch_channel_playlists(access_token)
    created: list[str] = []

    for key, display_title in targets.items():
        if mapping.get(key):
            continue
        # Match by full title or English/Bangla segment
        norm_full = display_title.strip().lower()
        key_words = key.replace("_", " ").lower()
        matched_id = remote_by_title.get(norm_full)
        if not matched_id:
            for r_title, r_id in remote_by_title.items():
                if key_words in r_title or norm_full.split("|")[0].strip() in r_title:
                    matched_id = r_id
                    break
        if matched_id:
            mapping[key] = matched_id
        elif create_missing:
            new_id = await create_youtube_playlist(
                access_token,
                title=display_title,
                description=f"Automated {display_title} playlist managed by News Video Publisher.",
            )
            mapping[key] = new_id
            created.append(display_title)

    return mapping, created
