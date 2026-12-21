"""Tests for network-drop-proof 16 MB chunked resumable upload recovery."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx

from publisher.uploaders.youtube import YouTubeUploader, parse_resume_range_header


def test_parse_resume_range_header() -> None:
    assert parse_resume_range_header("bytes=0-16777215") == 16777216
    assert parse_resume_range_header("bytes=0-262143") == 262144
    assert parse_resume_range_header(None) == 0
    assert parse_resume_range_header("invalid") == 0


def test_youtube_resumable_recovers_from_mid_upload_network_drop(tmp_path: Path) -> None:
    video = tmp_path / "big_news.mp4"
    # 600 KB file with 256 KB chunk size -> 3 chunks
    video.write_bytes(b"A" * (600 * 1024))

    progress_events: list[int] = []

    async def on_prog(pct: int, _done: float, _total: float) -> None:
        progress_events.append(pct)

    state = {"received_end": -1, "dropped_once": False}

    def handler(request: httpx.Request) -> httpx.Response:
        cr = request.headers.get("Content-Range", "")
        if cr.startswith("bytes */"):
            if state["received_end"] >= 0:
                return httpx.Response(308, headers={"Range": f"bytes=0-{state['received_end']}"})
            return httpx.Response(308)

        # Parse "bytes start-end/total"
        byte_range = cr.replace("bytes ", "").split("/")[0]
        start_b, end_b = (int(x) for x in byte_range.split("-"))
        total_b = int(cr.split("/")[1])

        # Simulate internet dropping right on the second chunk!
        if start_b > 0 and not state["dropped_once"]:
            state["dropped_once"] = True
            raise httpx.ConnectError("Simulated Wi-Fi/ISP drop", request=request)

        state["received_end"] = end_b
        if end_b + 1 >= total_b:
            return httpx.Response(200, json={"id": "RESUMED_VIDEO_OK"})
        return httpx.Response(308, headers={"Range": f"bytes=0-{end_b}"})

    async def _run() -> dict[str, Any]:
        uploader = YouTubeUploader(
            client_secret_path=tmp_path / "s.json",
            token_path=tmp_path / "t.json",
            chunk_size=256 * 1024,
            on_progress=on_prog,
        )
        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as client:
            return await uploader._upload_file_resumable(
                client,
                "https://www.googleapis.com/upload/youtube/v3/videos?upload_id=test",
                video,
                video.stat().st_size,
            )

    result = asyncio.run(_run())
    assert result["id"] == "RESUMED_VIDEO_OK"
    assert state["dropped_once"] is True
    assert 100 in progress_events
