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
    """Create PostgreSQL tables and apply safe idempotent column migrations."""
    from sqlalchemy import text

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)

    async def _run() -> None:
        engine = create_engine(settings.database_url)
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text(
                    "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS priority INTEGER NOT NULL DEFAULT 0"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS route_tag VARCHAR(64) NOT NULL DEFAULT 'all'"
                )
            )
            await conn.execute(
                text(
                    "ALTER TABLE connected_accounts ADD COLUMN IF NOT EXISTS route_tag VARCHAR(64) NOT NULL DEFAULT 'all'"
                )
            )
            for stmt in (
                "ALTER TYPE job_status ADD VALUE IF NOT EXISTS 'pending_approval'",
                "ALTER TYPE job_status ADD VALUE IF NOT EXISTS 'dlq'",
                "ALTER TYPE platform_name ADD VALUE IF NOT EXISTS 'instagram'",
                "ALTER TYPE platform_name ADD VALUE IF NOT EXISTS 'telegram_channel'",
                "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS editor_name VARCHAR(100) NOT NULL DEFAULT 'default_editor'",
                "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS approval_reason TEXT",
                "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS scheduled_for TIMESTAMPTZ",
                "ALTER TABLE video_jobs ALTER COLUMN file_size_bytes TYPE BIGINT",
                "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS shorts_path TEXT",
                "ALTER TABLE video_jobs ADD COLUMN IF NOT EXISTS srt_path TEXT",
                "ALTER TABLE platform_uploads ADD COLUMN IF NOT EXISTS views_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE platform_uploads ADD COLUMN IF NOT EXISTS likes_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE platform_uploads ADD COLUMN IF NOT EXISTS comments_count INTEGER NOT NULL DEFAULT 0",
                "ALTER TABLE connected_accounts ADD COLUMN IF NOT EXISTS description_footer TEXT NOT NULL DEFAULT ''",
                "ALTER TABLE connected_accounts ADD COLUMN IF NOT EXISTS playlist_map JSONB",
                "ALTER TABLE connected_accounts ADD COLUMN IF NOT EXISTS logo_path TEXT",
                "ALTER TABLE dashboard_users ADD COLUMN IF NOT EXISTS email VARCHAR(255)",
                "ALTER TABLE dashboard_users ADD COLUMN IF NOT EXISTS reset_token_hash VARCHAR(64)",
                "ALTER TABLE dashboard_users ADD COLUMN IF NOT EXISTS reset_expires_at TIMESTAMPTZ",
            ):
                await conn.execute(text(stmt))
        await engine.dispose()

    asyncio.run(_run())
    typer.echo("Database schema initialized & migrated successfully.")


@app.command("sync-metrics")
def sync_metrics() -> None:
    """Sync live YouTube Views, Likes, and Comments into PostgreSQL."""
    from publisher.analytics_sync import sync_youtube_performance_metrics
    from publisher.db.session import create_session_factory, session_scope

    settings = get_settings()

    async def _run() -> dict[str, int]:
        engine = create_engine(settings.database_url)
        factory = create_session_factory(engine)
        try:
            async with session_scope(factory) as session:
                return await sync_youtube_performance_metrics(session, settings)
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    typer.echo(f"Synced YouTube metrics: checked={res['checked']}, updated={res['updated']}")


@app.command("make-short")
def make_short(
    video: str = typer.Argument(..., help="Source 16:9 video path."),
    output: str = typer.Argument(..., help="Destination 9:16 vertical .mp4 path."),
) -> None:
    """Convert a 16:9 news video into a head-safe 9:16 vertical Shorts/Reels clip."""
    from pathlib import Path

    from publisher.media.shorts import convert_to_vertical_short

    res = convert_to_vertical_short(Path(video), Path(output))
    if res is None:
        typer.echo("[ERROR] Conversion failed.")
        raise typer.Exit(code=1)
    typer.echo(f"[OK] Created vertical Short: {res}")


@app.command("create-user")
def create_user(
    username: str = typer.Argument(..., help="Dashboard username."),
    role: str = typer.Option("editor", "--role", help="Role: editor | chief | admin."),
) -> None:
    """Create an RBAC user for the local dashboard (hidden password prompt)."""
    import getpass

    from publisher.db.models import DashboardUser
    from publisher.db.session import create_session_factory, session_scope
    from publisher.security.rbac import UserRole, hash_password

    parsed_role = UserRole(role.lower())
    pw = getpass.getpass("Password (hidden): ").strip()
    if len(pw) < 6:
        typer.echo("[ERROR] Password must be at least 6 characters.")
        raise typer.Exit(code=1)

    settings = get_settings()

    async def _run() -> None:
        engine = create_engine(settings.database_url)
        factory = create_session_factory(engine)
        try:
            async with session_scope(factory) as session:
                session.add(
                    DashboardUser(
                        username=username.strip(),
                        role=parsed_role.value,
                        password_hash=hash_password(pw),
                        is_active=True,
                    )
                )
        finally:
            await engine.dispose()

    asyncio.run(_run())
    typer.echo(f"[OK] Created {parsed_role.value} user: {username}")


@app.command("cleanup")
def cleanup(
    hours: float = typer.Option(24.0, "--hours", help="Delete completed local videos older than N hours."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Preview files without deleting."),
) -> None:
    """Clean up completed local video files to protect NVMe disk space."""
    from publisher.db.session import create_session_factory, session_scope
    from publisher.maintenance import cleanup_completed_videos

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)

    async def _run() -> dict[str, int | float]:
        engine = create_engine(settings.database_url)
        factory = create_session_factory(engine)
        try:
            async with session_scope(factory) as session:
                return await cleanup_completed_videos(
                    session, older_than_hours=hours, dry_run=dry_run
                )
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    typer.echo(
        f"Cleanup ({'DRY RUN' if dry_run else 'APPLIED'}): "
        f"{res['deleted_files']} file(s), {res['freed_mb']} MB freed."
    )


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
    from publisher.watcher.daemon import enqueue_discovered_bundles

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    queued_count, skipped_count = asyncio.run(enqueue_discovered_bundles(settings))
    typer.echo(f"Enqueued {queued_count} job(s), skipped {skipped_count} duplicate(s).")


@app.command("dashboard")
def dashboard(
    host: str = typer.Option("127.0.0.1", "--host", help="Bind host (keep 127.0.0.1 for security)."),
    port: int = typer.Option(8787, "--port", help="Local dashboard port."),
) -> None:
    """Start the local-only dynamic web dashboard (default: http://127.0.0.1:8787)."""
    import uvicorn

    if host not in {"127.0.0.1", "localhost", "::1"}:
        typer.echo(
            "[WARN] Binding dashboard outside localhost is discouraged for security. "
            "Use Tailscale/WireGuard if remote access is needed."
        )

    uvicorn.run("publisher.dashboard.app:app", host=host, port=port, log_level="info")


@app.command("watch")
def watch(
    interval: float = typer.Option(30.0, "--interval", help="Inbox poll interval in seconds."),
) -> None:
    """Continuously watch inbox and enqueue validated bundles to Redis/ARQ."""
    from publisher.watcher.daemon import run_watch_loop

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    asyncio.run(run_watch_loop(settings, poll_interval_seconds=interval))


@app.command("telegram-bot")
def telegram_bot() -> None:
    """Run the authorized Telegram Kill-Switch admin bot (/pause, /resume, /status)."""
    from publisher.notifications.telegram_bot import run_telegram_admin_bot

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    asyncio.run(run_telegram_admin_bot(settings))


@app.command("backup-db")
def backup_db() -> None:
    """Run cross-platform PostgreSQL backup and upload to Cloudflare R2."""
    from pathlib import Path

    from publisher.maintenance import run_cross_platform_backup

    settings = get_settings()
    configure_logging(settings.log_level, settings.log_dir)
    res = run_cross_platform_backup(settings, Path.cwd())
    typer.echo(f"[OK] Backup: {res['file']} | R2 uploaded: {res['r2_uploaded']}")


@app.command("upload-backup")
def upload_backup(
    backup_file: str = typer.Argument(..., help="Path to local .sql.gz backup file."),
) -> None:
    """Upload a local PostgreSQL backup archive to the Cloudflare R2 backup bucket."""
    from pathlib import Path

    from publisher.uploaders.r2 import upload_file_to_r2

    settings = get_settings()
    if not (
        settings.r2_account_id
        and settings.r2_backup_bucket
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
    ):
        typer.echo("[SKIP] R2 backup credentials not configured in .env")
        return

    path = Path(backup_file).resolve()
    key = f"postgres/{path.name}"
    upload_file_to_r2(
        local_path=path,
        object_key=key,
        bucket=settings.r2_backup_bucket,
        account_id=settings.r2_account_id,
        access_key_id=settings.r2_access_key_id,
        secret_access_key=settings.r2_secret_access_key,
        content_type="application/gzip",
    )
    typer.echo(f"[OK] Uploaded backup to r2://{settings.r2_backup_bucket}/{key}")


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
