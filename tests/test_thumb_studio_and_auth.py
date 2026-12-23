"""Tests for Face-Aware Thumbnail Studio, custom fonts/templates, webhooks, and auth reset."""

from __future__ import annotations

from pathlib import Path

from PIL import Image

from publisher.dashboard.auth_routes import _hash_reset_code
from publisher.media.face_snapshots import (
    FaceBox,
    compute_head_safe_crop,
    extract_subject_snapshots,
)
from publisher.media.thumb_maker import list_available_fonts, render_news_thumbnail
from publisher.notifications.webhook import sign_webhook_payload


def test_head_safe_crop_never_chops_above_forehead() -> None:
    face = FaceBox(x=400, y=200, w=120, h=120)
    x0, y0, x1, y1 = compute_head_safe_crop(face, 1280, 720)
    assert y0 < face.y  # Clear headroom above forehead
    assert y1 > face.y + face.h  # Includes shoulders below chin
    assert x0 < face.x and x1 > face.x + face.w


def test_face_snapshot_extraction_and_news_thumbnail_rendering(tmp_path: Path) -> None:
    sample = Path("/tmp/nvp_test_3s.mp4")
    if sample.is_file():
        snaps = extract_subject_snapshots(sample, tmp_path / "snaps", max_frames=2, sample_points=4)
        assert len(snaps) >= 1
        src_img = snaps[0].path
    else:
        src_img = tmp_path / "src.jpg"
        Image.new("RGB", (1280, 720), color=(30, 60, 120)).save(src_img)

    fonts_dir = tmp_path / "fonts"
    templates_dir = tmp_path / "templates"
    fonts_dir.mkdir()
    templates_dir.mkdir()

    fonts = list_available_fonts(fonts_dir)
    assert len(fonts) >= 1

    out_jpg = render_news_thumbnail(
        source_image=src_img,
        output_path=tmp_path / "out_thumb.jpg",
        headline="ঢাকায় আজ নতুন মেট্রোরেল স্টেশন উদ্বোধন",
        badge_text="BREAKING NEWS",
        template_id="breaking_red",
        font_id=fonts[0]["id"],
        fonts_dir=fonts_dir,
        templates_dir=templates_dir,
    )
    assert out_jpg.is_file()
    with Image.open(out_jpg) as rendered:
        assert rendered.size == (1280, 720)


def test_webhook_hmac_and_reset_code_hashing() -> None:
    sig1 = sign_webhook_payload(b'{"id":"1"}', "secret")
    sig2 = sign_webhook_payload(b'{"id":"1"}', "secret")
    assert sig1 == sig2 and len(sig1) == 64
    assert len(_hash_reset_code("123456")) == 64
