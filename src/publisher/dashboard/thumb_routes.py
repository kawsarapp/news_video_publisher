"""FastAPI routes for Face-Aware Thumbnail Studio, custom templates, and custom fonts."""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, VideoJob
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.media.face_snapshots import extract_subject_snapshots
from publisher.media.thumb_maker import (
    BUILTIN_TEMPLATES,
    list_available_fonts,
    render_news_thumbnail,
)
from publisher.security.validator import FileValidationError, ensure_within_directory

PROJECT_ROOT = Path(__file__).resolve().parents[3]
THUMBS_DIR = PROJECT_ROOT / "data" / "thumbnails"
FONTS_DIR = PROJECT_ROOT / "data" / "fonts"
TEMPLATES_DIR = PROJECT_ROOT / "data" / "templates"
SAFE_NAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")


class RenderThumbnailRequest(BaseModel):
    job_id: str
    snapshot_filename: str
    headline: str = Field(min_length=2, max_length=140)
    badge_text: str = Field(default="BREAKING NEWS", max_length=40)
    template_id: str = Field(default="breaking_red", max_length=120)
    font_id: str = Field(default="", max_length=120)
    attach_to_job: bool = True


def build_thumb_router(settings_override: Settings | None = None) -> APIRouter:
    """Create routes for face snapshot extraction, font/template uploads, and thumbnail rendering."""
    router = APIRouter()

    def _cfg() -> Settings:
        return settings_override or get_settings()

    @router.get("/api/thumbnails/assets")
    async def list_thumb_assets() -> dict[str, Any]:
        FONTS_DIR.mkdir(parents=True, exist_ok=True)
        TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)

        templates = list(BUILTIN_TEMPLATES)
        for p in sorted(TEMPLATES_DIR.iterdir()):
            if p.is_file() and p.suffix.lower() == ".png":
                templates.append({"id": f"custom:{p.name}", "name": f"Custom PNG: {p.stem}"})

        return {
            "templates": templates,
            "fonts": list_available_fonts(FONTS_DIR),
        }

    @router.post("/api/thumbnails/upload-font")
    async def upload_custom_font(font: Annotated[UploadFile, File(...)]) -> dict[str, Any]:
        FONTS_DIR.mkdir(parents=True, exist_ok=True)
        orig = Path(font.filename or "font.ttf").name
        ext = Path(orig).suffix.lower()
        if ext not in {".ttf", ".otf"}:
            raise HTTPException(status_code=400, detail="Only .ttf and .otf font files allowed.")
        safe_name = SAFE_NAME_RE.sub("_", orig)
        target = FONTS_DIR / safe_name
        data = await font.read()
        if len(data) > 25 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Font file too large (max 25 MB).")
        target.write_bytes(data)

        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="thumbnail_font_uploaded",
                        actor="dashboard",
                        message=f"Uploaded custom thumbnail font: {safe_name}",
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return {"ok": True, "font": safe_name}

    @router.post("/api/thumbnails/upload-template")
    async def upload_custom_template(template: Annotated[UploadFile, File(...)]) -> dict[str, Any]:
        TEMPLATES_DIR.mkdir(parents=True, exist_ok=True)
        orig = Path(template.filename or "overlay.png").name
        if Path(orig).suffix.lower() != ".png":
            raise HTTPException(status_code=400, detail="Custom templates must be transparent .png files.")
        safe_name = SAFE_NAME_RE.sub("_", orig)
        target = TEMPLATES_DIR / safe_name
        data = await template.read()
        if len(data) > 20 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="Template file too large (max 20 MB).")
        target.write_bytes(data)

        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="thumbnail_template_uploaded",
                        actor="dashboard",
                        message=f"Uploaded custom PNG template: {safe_name}",
                    )
                )
        except (OSError, SQLAlchemyError):
            pass
        finally:
            await engine.dispose()
        return {"ok": True, "template": f"custom:{safe_name}"}

    @router.post("/api/thumbnails/extract/{job_id}")
    async def extract_job_snapshots(job_id: str) -> dict[str, Any]:
        """Extract multiple face-detected subject snapshots from a job's video."""
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                job = (
                    await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                ).scalar_one_or_none()
                if job is None:
                    raise HTTPException(status_code=404, detail="Job not found")
                video_path = Path(job.video_path)
                bundle_name = job.bundle_name
        finally:
            await engine.dispose()

        if not video_path.is_file():
            raise HTTPException(status_code=404, detail=f"Video file not found: {video_path.name}")

        safe_job = SAFE_NAME_RE.sub("", job_id)
        if not safe_job:
            raise HTTPException(status_code=400, detail="Invalid job_id")
        out_dir = ensure_within_directory(THUMBS_DIR / safe_job, THUMBS_DIR)
        try:
            snaps = await asyncio.to_thread(extract_subject_snapshots, video_path, out_dir)
        except (OSError, RuntimeError) as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="face_snapshots_extracted",
                        job_id=job_id,
                        actor="dashboard",
                        message=f"Extracted {len(snaps)} face/subject snapshot(s) from {bundle_name}",
                    )
                )
        finally:
            await engine.dispose()

        return {
            "ok": True,
            "job_id": job_id,
            "snapshots": [
                {
                    "filename": s.filename,
                    "url": f"/api/thumbnails/file/{job_id}/{s.filename}",
                    "timestamp_sec": s.timestamp_sec,
                    "face_count": s.face_count,
                    "sharpness": s.sharpness,
                    "kind": s.kind,
                }
                for s in snaps
            ],
        }

    @router.post("/api/thumbnails/render")
    async def render_job_thumbnail(body: RenderThumbnailRequest) -> dict[str, Any]:
        """Render a 1280x720 news thumbnail and optionally attach it to the VideoJob."""
        safe_job = SAFE_NAME_RE.sub("", body.job_id)
        if not safe_job:
            raise HTTPException(status_code=400, detail="Invalid job_id")
        try:
            job_dir = ensure_within_directory(THUMBS_DIR / safe_job, THUMBS_DIR)
            src_img = ensure_within_directory(job_dir / body.snapshot_filename, job_dir)
        except FileValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not src_img.is_file():
            raise HTTPException(status_code=404, detail="Snapshot file not found")

        out_name = "rendered_thumb.jpg"
        out_path = job_dir / out_name
        await asyncio.to_thread(
            render_news_thumbnail,
            source_image=src_img,
            output_path=out_path,
            headline=body.headline,
            badge_text=body.badge_text,
            template_id=body.template_id,
            font_id=body.font_id,
            fonts_dir=FONTS_DIR,
            templates_dir=TEMPLATES_DIR,
        )

        if body.attach_to_job:
            settings = _cfg()
            engine = create_engine(settings.database_url)
            try:
                factory = create_session_factory(engine)
                async with session_scope(factory) as session:
                    job = (
                        await session.execute(select(VideoJob).where(VideoJob.id == body.job_id))
                    ).scalar_one_or_none()
                    if job is not None:
                        job.thumbnail_path = str(out_path)
                        session.add(
                            AuditLog(
                                event_type="thumbnail_rendered_and_attached",
                                job_id=job.id,
                                actor="dashboard",
                                message=(
                                    f"Rendered thumbnail ({body.template_id}) for {job.bundle_name}"
                                ),
                            )
                        )
            finally:
                await engine.dispose()

        return {
            "ok": True,
            "url": f"/api/thumbnails/file/{body.job_id}/{out_name}",
            "attached": body.attach_to_job,
        }

    @router.get("/api/thumbnails/file/{job_id}/{filename}")
    async def serve_thumbnail_file(job_id: str, filename: str) -> FileResponse:
        safe_job = SAFE_NAME_RE.sub("", job_id)
        target_dir = THUMBS_DIR / safe_job
        try:
            file_path = ensure_within_directory(target_dir / filename, target_dir)
        except FileValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if not file_path.is_file():
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(file_path, media_type="image/jpeg")

    return router
