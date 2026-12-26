"""Newsroom Thumbnail Maker — head-safe framing, built-in & custom templates, custom fonts."""

from __future__ import annotations

import textwrap
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

TARGET_SIZE = (1280, 720)

BUILTIN_TEMPLATES = (
    {"id": "breaking_red", "name": "Breaking News Red Bar"},
    {"id": "classic_lower_third", "name": "Classic Navy & Gold Lower-Third"},
    {"id": "bold_top_banner", "name": "Bold Top News Strip"},
    {"id": "clean_badge", "name": "Clean Photo + Corner Badge"},
)

SYSTEM_FONT_CANDIDATES = (
    Path("/usr/share/fonts/truetype/noto/NotoSansBengaliUI-Medium.ttf"),
    Path("/usr/share/fonts/truetype/noto/NotoSansBengali-Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("C:/Windows/Fonts/NirmalaB.ttf"),
    Path("C:/Windows/Fonts/arialbd.ttf"),
)


def list_available_fonts(fonts_dir: Path) -> list[dict[str, str]]:
    """List user-uploaded .ttf/.otf fonts plus detected system Bangla/English fonts."""
    items: list[dict[str, str]] = []
    if fonts_dir.is_dir():
        for p in sorted(fonts_dir.iterdir()):
            if p.is_file() and p.suffix.lower() in {".ttf", ".otf"}:
                items.append({"id": p.name, "name": f"Custom: {p.stem}", "path": str(p)})
    for sys_font in SYSTEM_FONT_CANDIDATES:
        if sys_font.is_file():
            items.append(
                {"id": f"sys:{sys_font.name}", "name": f"System: {sys_font.stem}", "path": str(sys_font)}
            )
    if not items:
        items.append({"id": "default", "name": "Pillow Default Font", "path": ""})
    return items


def _resolve_font(font_id: str, fonts_dir: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    available = {f["id"]: f["path"] for f in list_available_fonts(fonts_dir)}
    chosen_path = available.get(font_id, "")
    if not chosen_path and available:
        chosen_path = next(iter(available.values()))
    if chosen_path and Path(chosen_path).is_file():
        try:
            return ImageFont.truetype(chosen_path, size=size)
        except OSError:
            pass
    return ImageFont.load_default()


def _fit_cover_head_safe(img: Image.Image, target_w: int, target_h: int) -> Image.Image:
    """Scale and crop to 1280x720 biased toward the upper third so heads are never cut off."""
    src_w, src_h = img.size
    scale = max(target_w / max(1, src_w), target_h / max(1, src_h))
    new_w, new_h = round(src_w * scale), round(src_h * scale)
    resized = img.resize((new_w, new_h), Image.Resampling.LANCZOS)
    left = max(0, (new_w - target_w) // 2)
    # Bias vertical crop toward top (20%) to preserve faces/heads
    top = max(0, int((new_h - target_h) * 0.2))
    return resized.crop((left, top, left + target_w, top + target_h))


def render_news_thumbnail(
    *,
    source_image: Path,
    output_path: Path,
    headline: str,
    badge_text: str = "BREAKING NEWS",
    template_id: str = "breaking_red",
    font_id: str = "",
    fonts_dir: Path,
    templates_dir: Path,
    logo_path: Path | None = None,
) -> Path:
    """Render a 1280x720 broadcast-grade news thumbnail with custom template & font."""
    base_img = Image.open(source_image).convert("RGB")
    canvas = _fit_cover_head_safe(base_img, TARGET_SIZE[0], TARGET_SIZE[1]).convert("RGBA")
    overlay = Image.new("RGBA", TARGET_SIZE, (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    headline_font = _resolve_font(font_id, fonts_dir, size=56)
    badge_font = _resolve_font(font_id, fonts_dir, size=30)

    # Custom uploaded PNG overlay template support (`custom:<filename.png>`) with traversal guard
    custom_png: Path | None = None
    if template_id.startswith("custom:"):
        raw_tpl_name = Path(template_id.removeprefix("custom:")).name
        candidate = (templates_dir / raw_tpl_name).resolve()
        if candidate.is_relative_to(templates_dir.resolve()) and candidate.is_file():
            custom_png = candidate

    if custom_png and custom_png.is_file():
        tpl = Image.open(custom_png).convert("RGBA").resize(TARGET_SIZE, Image.Resampling.LANCZOS)
        overlay = Image.alpha_composite(overlay, tpl)
        draw = ImageDraw.Draw(overlay)
        text_y = 555
    elif template_id == "classic_lower_third":
        draw.rectangle([(0, 515), (1280, 720)], fill=(12, 24, 58, 232))
        draw.rectangle([(0, 515), (1280, 524)], fill=(245, 180, 15, 255))
        if badge_text:
            draw.rectangle([(36, 462), (380, 515)], fill=(210, 28, 36, 255))
            draw.text((54, 471), badge_text[:28], font=badge_font, fill=(255, 255, 255, 255))
        text_y = 540
    elif template_id == "bold_top_banner":
        draw.rectangle([(0, 0), (1280, 170)], fill=(15, 20, 38, 225))
        draw.rectangle([(0, 170), (1280, 180)], fill=(225, 29, 45, 255))
        if badge_text:
            draw.rectangle([(36, 635), (370, 688)], fill=(225, 29, 45, 245))
            draw.text((54, 645), badge_text[:28], font=badge_font, fill=(255, 255, 255, 255))
        text_y = 26
    elif template_id == "clean_badge":
        draw.rectangle([(0, 560), (1280, 720)], fill=(0, 0, 0, 155))
        if badge_text:
            draw.rectangle([(36, 36), (370, 90)], fill=(220, 38, 38, 240))
            draw.text((54, 46), badge_text[:28], font=badge_font, fill=(255, 255, 255, 255))
        text_y = 580
    else:
        # Default: breaking_red
        draw.rectangle([(0, 510), (1280, 720)], fill=(14, 14, 22, 230))
        draw.rectangle([(0, 510), (16, 720)], fill=(225, 29, 45, 255))
        if badge_text:
            draw.rectangle([(36, 456), (390, 510)], fill=(225, 29, 45, 255))
            draw.text((54, 466), badge_text[:28], font=badge_font, fill=(255, 255, 255, 255))
        text_y = 536

    lines = textwrap.wrap(headline.strip(), width=34)[:2]
    for idx, line in enumerate(lines):
        y = text_y + idx * 68
        # Crisp dark drop shadow for broadcast readability
        draw.text((42, y + 3), line, font=headline_font, fill=(0, 0, 0, 220))
        color = (255, 232, 85, 255) if (idx == 0 and template_id == "breaking_red") else (255, 255, 255, 255)
        draw.text((40, y), line, font=headline_font, fill=color)

    composed = Image.alpha_composite(canvas, overlay)

    if logo_path and logo_path.is_file():
        logo = Image.open(logo_path).convert("RGBA")
        logo.thumbnail((170, 90), Image.Resampling.LANCZOS)
        composed.alpha_composite(logo, (1280 - logo.width - 28, 24))

    output_path.parent.mkdir(parents=True, exist_ok=True)
    composed.convert("RGB").save(output_path, format="JPEG", quality=93, optimize=True)
    return output_path
