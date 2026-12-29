"""Speech-to-Text (local faster-whisper or OpenAI Whisper API) + SRT subtitle generator."""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

import httpx
import structlog

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class TranscriptSegment:
    start: float
    end: float
    text: str


@dataclass(frozen=True, slots=True)
class TranscriptResult:
    text: str
    segments: list[TranscriptSegment]
    srt_content: str
    engine: str


def _format_srt_timestamp(seconds: float) -> str:
    ms_total = max(0, round(seconds * 1000))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def build_srt(segments: list[TranscriptSegment]) -> str:
    """Render transcript segments into standard SubRip (.srt) format."""
    blocks: list[str] = []
    for idx, seg in enumerate(segments, start=1):
        text = seg.text.strip()
        if not text:
            continue
        start_ts = _format_srt_timestamp(seg.start)
        end_ts = _format_srt_timestamp(seg.end)
        blocks.append(f"{idx}\n{start_ts} --> {end_ts}\n{text}\n")
    return "\n".join(blocks).strip()


def extract_audio_wav(video_path: Path, out_wav: Path) -> Path:
    """Extract 16kHz mono WAV audio from video using ffmpeg."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("ffmpeg is required for audio extraction.")
    proc = subprocess.run(
        [
            ffmpeg,
            "-y",
            "-i",
            str(video_path),
            "-vn",
            "-acodec",
            "pcm_s16le",
            "-ar",
            "16000",
            "-ac",
            "1",
            str(out_wav),
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extraction failed: {proc.stderr.strip()[:200]}")
    return out_wav


def _transcribe_local_faster_whisper(
    wav_path: Path, *, model_size: str = "small", language: str | None = None
) -> TranscriptResult:
    from faster_whisper import WhisperModel  # type: ignore[import-not-found]

    model = WhisperModel(model_size, device="cpu", compute_type="int8")
    raw_segments, _info = model.transcribe(str(wav_path), language=language, vad_filter=True)
    segments = [
        TranscriptSegment(start=float(s.start), end=float(s.end), text=str(s.text).strip())
        for s in raw_segments
        if str(s.text).strip()
    ]
    full_text = " ".join(s.text for s in segments).strip()
    return TranscriptResult(
        text=full_text,
        segments=segments,
        srt_content=build_srt(segments),
        engine=f"faster-whisper:{model_size}",
    )


async def _transcribe_openai_whisper(wav_path: Path, *, api_key: str) -> TranscriptResult:
    url = "https://api.openai.com/v1/audio/transcriptions"
    headers = {"Authorization": f"Bearer {api_key}"}
    with wav_path.open("rb") as handle:
        files = {"file": (wav_path.name, handle, "audio/wav")}
        data = {"model": "whisper-1", "response_format": "verbose_json"}
        async with httpx.AsyncClient(timeout=120.0) as client:
            resp = await client.post(url, headers=headers, data=data, files=files)
            resp.raise_for_status()
            body = resp.json()

    segments = [
        TranscriptSegment(
            start=float(s.get("start", 0.0)),
            end=float(s.get("end", 0.0)),
            text=str(s.get("text", "")).strip(),
        )
        for s in body.get("segments", [])
        if str(s.get("text", "")).strip()
    ]
    full_text = str(body.get("text") or " ".join(s.text for s in segments)).strip()
    return TranscriptResult(
        text=full_text,
        segments=segments,
        srt_content=build_srt(segments),
        engine="openai:whisper-1",
    )


async def transcribe_video(
    video_path: Path,
    *,
    openai_api_key: str = "",
    local_model_size: str = "small",
    language: str | None = None,
) -> TranscriptResult | None:
    """Transcribe video audio (prefers $0 local faster-whisper, falls back to OpenAI Whisper)."""
    with tempfile.TemporaryDirectory() as tmp:
        wav_path = Path(tmp) / "audio.wav"
        try:
            extract_audio_wav(video_path, wav_path)
        except RuntimeError as exc:
            logger.warning("audio_extract_skipped", video=video_path.name, error=str(exc))
            return None

        try:
            return _transcribe_local_faster_whisper(
                wav_path, model_size=local_model_size, language=language
            )
        except ImportError:
            logger.info("faster_whisper_not_installed_checking_openai_fallback")
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("local_whisper_failed", error=str(exc))

        if openai_api_key:
            try:
                return await _transcribe_openai_whisper(wav_path, api_key=openai_api_key)
            except (httpx.HTTPError, OSError, ValueError) as exc:
                logger.warning("openai_whisper_failed", error=str(exc))

    return None


async def translate_segments_to_english_srt(
    segments: list[TranscriptSegment],
    *,
    ai_provider: str = "openai",
    ai_model: str = "gpt-4o-mini",
    ai_api_key: str = "",
) -> str:
    """Translate Bangla transcript segments to crisp broadcast English SRT preserving timestamps (#11)."""
    if not segments or not ai_api_key or ai_provider == "disabled":
        return ""

    numbered = "\n".join(f"{i + 1}|||{s.text.strip()}" for i, s in enumerate(segments[:120]))
    prompt = (
        "Translate each numbered Bangla news subtitle line into concise, accurate English. "
        "Keep the exact format `NUMBER|||ENGLISH TEXT`, one per line, with no extra commentary.\n\n"
        + numbered
    )

    raw_reply = ""
    try:
        async with httpx.AsyncClient(timeout=35.0) as client:
            if ai_provider == "openai":
                resp = await client.post(
                    "https://api.openai.com/v1/chat/completions",
                    headers={"Authorization": f"Bearer {ai_api_key}"},
                    json={
                        "model": ai_model or "gpt-4o-mini",
                        "temperature": 0.1,
                        "messages": [{"role": "user", "content": prompt}],
                    },
                )
                resp.raise_for_status()
                raw_reply = str(resp.json()["choices"][0]["message"]["content"])
            elif ai_provider == "gemini":
                url = (
                    f"https://generativelanguage.googleapis.com/v1beta/models/"
                    f"{ai_model or 'gemini-2.0-flash'}:generateContent?key={ai_api_key}"
                )
                resp = await client.post(
                    url,
                    json={"contents": [{"parts": [{"text": prompt}]}]},
                )
                resp.raise_for_status()
                raw_reply = str(
                    resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                )
    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
        logger.warning("english_srt_translation_failed", error=str(exc))
        return ""

    translated_map: dict[int, str] = {}
    for line in raw_reply.splitlines():
        if "|||" not in line:
            continue
        left, right = line.split("|||", 1)
        idx_digits = "".join(ch for ch in left if ch.isdigit())
        if idx_digits and right.strip():
            translated_map[int(idx_digits)] = right.strip()

    if not translated_map:
        return ""

    en_segments = [
        TranscriptSegment(
            start=seg.start,
            end=seg.end,
            text=translated_map.get(i + 1, seg.text),
        )
        for i, seg in enumerate(segments[:120])
    ]
    return build_srt(en_segments)
