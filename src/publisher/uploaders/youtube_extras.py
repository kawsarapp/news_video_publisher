"""YouTube post-upload helpers: Auto Chapters, First Comment, and SRT Captions."""

from __future__ import annotations

import httpx
import structlog

from publisher.media.transcriber import TranscriptSegment

logger = structlog.get_logger(__name__)

YOUTUBE_COMMENTS_URL = "https://www.googleapis.com/youtube/v3/commentThreads?part=snippet"
YOUTUBE_CAPTIONS_UPLOAD_URL = (
    "https://www.googleapis.com/upload/youtube/v3/captions?part=snippet&uploadType=multipart"
)


def _fmt_chapter_time(seconds: float) -> str:
    total = max(0, int(seconds))
    mins, secs = divmod(total, 60)
    hours, mins = divmod(mins, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def build_youtube_chapters(
    segments: list[TranscriptSegment],
    *,
    min_gap_seconds: float = 30.0,
    max_chapters: int = 8,
) -> str:
    """Build YouTube-compatible timestamp chapters (starting at 00:00) from transcript segments."""
    if not segments:
        return ""
    chapters: list[str] = ["00:00 মূল সংবাদ"]
    last_ts = 0.0
    for seg in segments:
        if len(chapters) >= max_chapters:
            break
        if seg.start - last_ts >= min_gap_seconds and seg.text.strip():
            label = seg.text.strip()[:55].rstrip(".,;:")
            chapters.append(f"{_fmt_chapter_time(seg.start)} {label}")
            last_ts = seg.start
    if len(chapters) < 2:
        return ""
    return "\n\nঅধ্যায়সমূহ (Chapters):\n" + "\n".join(chapters)


async def post_youtube_first_comment(
    *,
    access_token: str,
    video_id: str,
    comment_text: str,
    timeout_seconds: float = 20.0,
) -> str | None:
    """Post an automated engagement/CTA first comment on a newly uploaded YouTube video."""
    text = comment_text.strip()
    if not text:
        return None
    headers = {"Authorization": f"Bearer {access_token}"}
    payload = {
        "snippet": {
            "videoId": video_id,
            "topLevelComment": {"snippet": {"textOriginal": text[:1000]}},
        }
    }
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(YOUTUBE_COMMENTS_URL, headers=headers, json=payload)
            resp.raise_for_status()
            comment_id = str(resp.json().get("id") or "")
        logger.info("youtube_first_comment_posted", video_id=video_id, comment_id=comment_id)
        return comment_id
    except httpx.HTTPError as exc:
        logger.warning("youtube_comment_failed", video_id=video_id, error=str(exc))
        return None


async def upload_youtube_srt_caption(
    *,
    access_token: str,
    video_id: str,
    srt_content: str,
    language: str = "bn",
    name: str = "Auto Captions",
    timeout_seconds: float = 30.0,
) -> bool:
    """Upload an .srt subtitle track to YouTube Data API v3."""
    if not srt_content.strip():
        return False
    headers = {"Authorization": f"Bearer {access_token}"}
    meta_json = (
        f'{{"snippet":{{"videoId":"{video_id}","language":"{language}",'
        f'"name":"{name}","isDraft":false}}}}'
    )
    files = {
        "metadata": ("metadata.json", meta_json.encode("utf-8"), "application/json; charset=UTF-8"),
        "media": ("captions.srt", srt_content.encode("utf-8"), "application/octet-stream"),
    }
    try:
        async with httpx.AsyncClient(timeout=timeout_seconds) as client:
            resp = await client.post(YOUTUBE_CAPTIONS_UPLOAD_URL, headers=headers, files=files)
            resp.raise_for_status()
        logger.info("youtube_srt_uploaded", video_id=video_id, language=language)
        return True
    except httpx.HTTPError as exc:
        logger.warning("youtube_srt_upload_failed", video_id=video_id, error=str(exc))
        return False


async def upload_bilingual_subtitles(
    *,
    access_token: str,
    video_id: str,
    bangla_srt: str,
    english_srt: str = "",
) -> dict[str, bool]:
    """Upload Bangla (`bn`) and optional English (`en`) SRT caption tracks to YouTube (#11)."""
    out: dict[str, bool] = {"bn": False, "en": False}
    if bangla_srt.strip():
        out["bn"] = await upload_youtube_srt_caption(
            access_token=access_token,
            video_id=video_id,
            srt_content=bangla_srt,
            language="bn",
            name="Bangla (Auto)",
        )
    if english_srt.strip():
        out["en"] = await upload_youtube_srt_caption(
            access_token=access_token,
            video_id=video_id,
            srt_content=english_srt,
            language="en",
            name="English (Auto)",
        )
    return out
