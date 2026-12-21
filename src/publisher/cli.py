"""Command-line interface for operating News Video Publisher."""

from __future__ import annotations

import asyncio

import structlog
import typer
from redis.asyncio import Redis

from publisher.config import get_settings
from publisher.db.models import Base
from publisher.db.session import create_engine
from publisher.logging_config import configure_logging
from publisher.queue.worker import KILL_SWITCH_KEY
from publisher.watcher.inbox import discover_ready_bundles

app = typer.Typer(
    name="nvp",
    help="News Video Publisher — secure, high-throughput video automation CLI.",
    no_args_is_help=True,
)
logger = structlog.get_logger(__name__)


@app.command("init-db")
def init_db() -> None:
    """Create PostgreSQL tables idempotently."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)

    async def _run() -> None:
        engine = create_engine(settings.database_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        await engine.dispose()

    asyncio.run(_run())
    typer.echo("Database schema initialized successfully.")


@app.command("scan-inbox")
def scan_inbox() -> None:
    """Validate and list ready export bundles in the inbox folder."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    bundles = discover_ready_bundles(settings)
    typer.echo(f"Found {len(bundles)} valid bundle(s) ready for processing.")
    for bundle in bundles:
        typer.echo(
            f"  - {bundle.stem} | video={bundle.video.path.name} "
            f"| sha256={bundle.video.sha256[:12]}... "
            f"| meta={bundle.metadata_file.path.name if bundle.metadata_file else 'none'} "
            f"| thumb={bundle.thumbnail_file.path.name if bundle.thumbnail_file else 'none'}"
        )


@app.command("pause")
def pause() -> None:
    """Activate emergency kill switch in Redis (stops new uploads immediately)."""
    settings = get_settings()

    async def _run() -> None:
        redis = Redis.from_url(settings.redis_url)
        await redis.set(KILL_SWITCH_KEY, "1")
        await redis.aclose()

    asyncio.run(_run())
    typer.echo("KILL SWITCH ACTIVE: All upload workers paused.")


@app.command("resume")
def resume() -> None:
    """Clear emergency kill switch in Redis."""
    settings = get_settings()

    async def _run() -> None:
        redis = Redis.from_url(settings.redis_url)
        await redis.delete(KILL_SWITCH_KEY)
        await redis.aclose()

    asyncio.run(_run())
    typer.echo("KILL SWITCH CLEARED: Upload workers resumed.")


@app.command("enqueue")
def enqueue() -> None:
    """Validate inbox bundles, save jobs in PostgreSQL, and enqueue to Redis/ARQ."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    bundles = discover_ready_bundles(settings)
    if not bundles:
        typer.echo("No valid bundles found in inbox.")
        return

    from arq import create_pool
    from arq.connections import RedisSettings
    from sqlalchemy import select

    from publisher.db.models import AuditLog, JobStatus, VideoJob
    from publisher.db.session import create_session_factory, session_scope
    from publisher.security.sanitizer import sanitize_editor_text

    async def _run() -> tuple[int, int]:
        engine = create_engine(settings.database_url)
        session_factory = create_session_factory(engine)
        redis_pool = await create_pool(RedisSettings.from_dsn(settings.redis_url))
        queued = 0
        skipped = 0
        try:
            for bundle in bundles:
                raw_text = ""
                if bundle.metadata_file is not None:
                    raw_text = sanitize_editor_text(
                        bundle.metadata_file.path.read_text(encoding="utf-8", errors="replace")
                    )

                async with session_scope(session_factory) as session:
                    existing = await session.execute(
                        select(VideoJob.id).where(VideoJob.sha256_hash == bundle.video.sha256)
                    )
                    if existing.scalar_one_or_none() is not None:
                        skipped += 1
                        continue

                    job = VideoJob(
                        bundle_name=bundle.stem,
                        video_path=str(bundle.video.path),
                        metadata_path=(
                            str(bundle.metadata_file.path) if bundle.metadata_file else None
                        ),
                        thumbnail_path=(
                            str(bundle.thumbnail_file.path) if bundle.thumbnail_file else None
                        ),
                        sha256_hash=bundle.video.sha256,
                        file_size_bytes=bundle.video.size_bytes,
                        editor_raw_text=raw_text,
                        status=JobStatus.PENDING,
                    )
                    session.add(job)
                    await session.flush()
                    job_id = job.id
                    session.add(
                        AuditLog(
                            event_type="job_enqueued",
                            job_id=job_id,
                            message=f"Enqueued bundle {bundle.stem}",
                        )
                    )

                await redis_pool.enqueue_job("process_video_job", job_id)
                queued += 1
        finally:
            await redis_pool.close()
            await engine.dispose()
        return queued, skipped

    queued_count, skipped_count = asyncio.run(_run())
    typer.echo(f"Enqueued {queued_count} job(s), skipped {skipped_count} duplicate(s).")


@app.command("test-seo")
def test_seo(
    text: str = typer.Argument(..., help="Sample news editor note or headline."),
) -> None:
    """Test AI SEO generation with the configured provider and print JSON output."""
    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)

    from publisher.ai.seo_engine import generate_seo_metadata

    seo = asyncio.run(generate_seo_metadata(text, "sample_news", settings))
    typer.echo(seo.model_dump_json(indent=2))


@app.command("test-upload-youtube")
def test_upload_youtube(
    video: str = typer.Argument(..., help="Path to a local .mp4/.mov/.mkv file inside inbox."),
    note: str = typer.Option(
        "নিউজ ভিডিও অটোমেশন টেস্ট আপলোড।",
        "--note",
        help="Editor title/caption used for AI SEO.",
    ),
) -> None:
    """Run a safe UNLISTED YouTube upload test with live AI SEO (no public post)."""
    from pathlib import Path

    from publisher.ai.seo_engine import generate_seo_metadata
    from publisher.security.validator import validate_incoming_file
    from publisher.uploaders.youtube import YouTubeUploader

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)

    video_path = Path(video).resolve()
    validate_incoming_file(video_path, video_path.parent)

    uploader = YouTubeUploader(
        client_secret_path=Path(settings.youtube_client_secret_path),
        token_path=Path(settings.youtube_token_path),
        privacy_status="unlisted",
    )

    async def _run() -> None:
        seo = await generate_seo_metadata(note, video_path.stem, settings)
        typer.echo(f"AI Title: {seo.title}")
        result = await uploader.upload(video_path=video_path, seo=seo)
        typer.echo(f"[OK] Uploaded (UNLISTED): {result.remote_url}")

    asyncio.run(_run())


@app.command("check-r2")
def check_r2() -> None:
    """Verify Cloudflare R2 credentials by uploading and deleting a tiny healthcheck object."""
    import tempfile
    from pathlib import Path

    from publisher.uploaders.r2 import delete_object_from_r2, upload_file_to_r2

    settings = get_settings()
    if not (
        settings.r2_account_id
        and settings.r2_bucket
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
    ):
        typer.echo("[ERROR] Missing R2_* settings in .env")
        raise typer.Exit(code=1)

    with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as tmp:
        tmp.write("nvp-r2-healthcheck")
        tmp_path = Path(tmp.name)

    key = "_healthcheck/nvp_probe.txt"
    try:
        upload_file_to_r2(
            local_path=tmp_path,
            object_key=key,
            bucket=settings.r2_bucket,
            account_id=settings.r2_account_id,
            access_key_id=settings.r2_access_key_id,
            secret_access_key=settings.r2_secret_access_key,
            content_type="text/plain",
        )
        delete_object_from_r2(
            object_key=key,
            bucket=settings.r2_bucket,
            account_id=settings.r2_account_id,
            access_key_id=settings.r2_access_key_id,
            secret_access_key=settings.r2_secret_access_key,
        )
    finally:
        tmp_path.unlink(missing_ok=True)

    typer.echo(f"[OK] Cloudflare R2 read/write/delete verified on bucket: {settings.r2_bucket}")


@app.command("check-youtube")
def check_youtube() -> None:
    """Verify YouTube OAuth token by fetching your channel title and playlists (read-only)."""
    settings = get_settings()
    if not settings.youtube_client_secret_path or not settings.youtube_token_path:
        raise typer.Exit(code=1)

    from pathlib import Path

    import httpx

    from publisher.uploaders.youtube import YouTubeUploader

    uploader = YouTubeUploader(
        client_secret_path=Path(settings.youtube_client_secret_path),
        token_path=Path(settings.youtube_token_path),
    )

    async def _run() -> None:
        async with httpx.AsyncClient(timeout=20.0) as client:
            token = await uploader._get_access_token(client)
            headers = {"Authorization": f"Bearer {token}"}
            ch_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/channels",
                params={"part": "snippet", "mine": "true"},
                headers=headers,
            )
            ch_resp.raise_for_status()
            channels = ch_resp.json().get("items", [])
            if not channels:
                typer.echo("Authorized, but no YouTube channel found on this account.")
                return
            ch = channels[0]
            typer.echo(f"Connected Channel : {ch['snippet']['title']} (id={ch['id']})")

            pl_resp = await client.get(
                "https://www.googleapis.com/youtube/v3/playlists",
                params={"part": "snippet", "mine": "true", "maxResults": 25},
                headers=headers,
            )
            pl_resp.raise_for_status()
            playlists = pl_resp.json().get("items", [])
            typer.echo(f"Playlists found   : {len(playlists)}")
            for pl in playlists:
                typer.echo(f"  - {pl['snippet']['title']} => {pl['id']}")

    asyncio.run(_run())


@app.command("status")
def status() -> None:
    """Check configuration safety flags and Redis kill switch status."""
    settings = get_settings()

    async def _run() -> str:
        try:
            redis = Redis.from_url(settings.redis_url, socket_connect_timeout=2)
            paused = await redis.get(KILL_SWITCH_KEY)
            await redis.aclose()
            return "PAUSED" if paused in (b"1", "1") else "RUNNING"
        except (OSError, TimeoutError, ValueError) as exc:
            return f"UNREACHABLE ({exc})"

    queue_state = asyncio.run(_run())
    typer.echo(f"Environment : {settings.environment}")
    typer.echo(f"DRY_RUN     : {settings.dry_run}")
    typer.echo(f"AI Provider : {settings.ai_provider} ({settings.ai_model})")
    typer.echo(f"Inbox Dir   : {settings.inbox_dir}")
    typer.echo(f"Redis State : {queue_state}")
