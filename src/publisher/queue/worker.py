"""High-throughput ARQ worker backed by Redis 7 and PostgreSQL 16."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import structlog
from arq import cron
from arq.connections import RedisSettings
from sqlalchemy import select

from publisher.ai.seo_engine import generate_seo_metadata
from publisher.cluster import publish_worker_heartbeat
from publisher.config import Settings, get_settings
from publisher.dashboard.analytics import set_job_progress
from publisher.db.models import (
    AuditLog,
    ConnectedAccount,
    JobStatus,
    Platform,
    PlatformUpload,
    UploadStatus,
    VideoJob,
)
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.media.gpu_optimizer import optimize_video_for_upload
from publisher.media.quality_guard import (
    analyze_broadcast_quality,
    normalize_broadcast_loudness,
)
from publisher.media.shorts import convert_to_vertical_short
from publisher.media.thumbnailer import generate_auto_thumbnail
from publisher.media.transcriber import (
    transcribe_video,
    translate_segments_to_english_srt,
)
from publisher.notifications.telegram import send_telegram_alert
from publisher.queue.retry_policy import classify_error_for_retry
from publisher.security.compliance import find_sensitive_keywords
from publisher.uploaders.base import BaseUploader, DryRunUploader
from publisher.uploaders.facebook import FacebookUploader
from publisher.uploaders.r2 import delete_object_from_r2, upload_file_to_r2
from publisher.uploaders.youtube import YouTubeUploader
from publisher.uploaders.youtube_extras import (
    post_youtube_first_comment,
    upload_bilingual_subtitles,
)

logger = structlog.get_logger(__name__)

KILL_SWITCH_KEY = "nvp:system:paused"


async def is_system_paused(redis: Any) -> bool:
    """Return True if the emergency kill switch is active in Redis."""
    value = await redis.get(KILL_SWITCH_KEY)
    return value in (b"1", "1", True)


def r2_staging_enabled(settings: Settings) -> bool:
    """Return True only when user explicitly enabled R2 staging AND provided keys."""
    return bool(
        settings.enable_r2_staging
        and settings.r2_account_id
        and settings.r2_bucket
        and settings.r2_access_key_id
        and settings.r2_secret_access_key
    )


def build_active_uploaders(settings: Settings) -> list[BaseUploader]:
    """Return configured live uploaders when DRY_RUN=false, else safe DryRunUploaders."""
    if settings.dry_run:
        return [DryRunUploader(Platform.YOUTUBE), DryRunUploader(Platform.FACEBOOK)]

    uploaders: list[BaseUploader] = []
    if settings.youtube_client_secret_path and settings.youtube_token_path:
        secret_p = Path(settings.youtube_client_secret_path)
        token_p = Path(settings.youtube_token_path)
        if secret_p.is_file() and token_p.is_file():
            uploaders.append(
                YouTubeUploader(
                    client_secret_path=secret_p,
                    token_path=token_p,
                    privacy_status=settings.youtube_privacy_status,
                )
            )
    if settings.facebook_page_id and settings.facebook_page_access_token:
        uploaders.append(
            FacebookUploader(
                page_id=settings.facebook_page_id,
                page_access_token=settings.facebook_page_access_token,
            )
        )
    return uploaders or [DryRunUploader(Platform.YOUTUBE)]


def filter_accounts_by_route(
    accounts: list[ConnectedAccount],
    route_tag: str,
) -> list[ConnectedAccount]:
    """Route a video to matching channels/pages (or all active accounts when route='all')."""
    tag = (route_tag or "all").strip().lower()
    if tag == "all":
        return accounts
    matched = [
        a for a in accounts if (a.route_tag or "all").strip().lower() in {"all", tag}
    ]
    return matched or accounts


def build_uploaders_from_accounts(
    accounts: list[ConnectedAccount],
    settings: Settings,
    *,
    route_tag: str = "all",
    on_progress: Any = None,
) -> list[tuple[str, BaseUploader]]:
    """Build labeled live uploaders from active ConnectedAccount DB rows."""
    routed = filter_accounts_by_route(accounts, route_tag)
    if settings.dry_run:
        if routed:
            return [
                (f"{a.platform.value}:{a.account_name}", DryRunUploader(a.platform))
                for a in routed
            ]
        return [
            ("youtube:dryrun", DryRunUploader(Platform.YOUTUBE)),
            ("facebook:dryrun", DryRunUploader(Platform.FACEBOOK)),
        ]

    labeled: list[tuple[str, BaseUploader]] = []
    yt_secret = Path(settings.youtube_client_secret_path or "./secrets/youtube_client_secret.json")

    for acct in routed:
        cred_path = Path(acct.credentials_path)
        if not cred_path.is_file():
            continue
        if acct.platform == Platform.YOUTUBE and yt_secret.is_file():
            labeled.append(
                (
                    f"youtube:{acct.account_name}",
                    YouTubeUploader(
                        client_secret_path=yt_secret,
                        token_path=cred_path,
                        privacy_status=acct.privacy_status,
                        on_progress=on_progress,
                    ),
                )
            )
        elif acct.platform == Platform.FACEBOOK:
            data = json.loads(cred_path.read_text(encoding="utf-8"))
            if data.get("page_id") and data.get("page_access_token"):
                labeled.append(
                    (
                        f"facebook:{acct.account_name}",
                        FacebookUploader(
                            page_id=str(data["page_id"]),
                            page_access_token=str(data["page_access_token"]),
                        ),
                    )
                )

    if labeled:
        return labeled
    return [(u.platform.value, u) for u in build_active_uploaders(settings)]


async def process_video_job(ctx: dict[str, Any], job_id: str) -> str:
    """Generate SEO metadata and dispatch parallel multi-channel platform uploads."""
    redis = ctx["redis"]
    if await is_system_paused(redis):
        logger.warning("kill_switch_active_job_deferred", job_id=job_id)
        return "paused"

    settings = get_settings()
    session_factory = ctx["session_factory"]

    async with session_scope(session_factory) as session:
        result = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
        job = result.scalar_one_or_none()
        if job is None:
            logger.error("job_not_found", job_id=job_id)
            return "not_found"

        active_accounts = (
            await session.execute(
                select(ConnectedAccount).where(ConnectedAccount.is_active.is_(True))
            )
        ).scalars().all()

        # Compliance 2-step approval gate for sensitive/legal news
        if (
            settings.enable_compliance_approval
            and job.approval_reason != "APPROVED"
            and (matched := find_sensitive_keywords(f"{job.bundle_name} {job.editor_raw_text}"))
        ):
            job.status = JobStatus.PENDING_APPROVAL
            job.approval_reason = f"Sensitive keywords: {', '.join(matched[:5])}"
            session.add(
                AuditLog(
                    event_type="job_held_for_approval",
                    severity="WARNING",
                    job_id=job.id,
                    message=f"Held {job.bundle_name} for Chief approval ({job.approval_reason})",
                )
            )
            await set_job_progress(redis, job_id, percent=15, stage="Pending Chief Approval")
            if settings.telegram_bot_token and settings.telegram_admin_chat_id:
                await send_telegram_alert(
                    bot_token=settings.telegram_bot_token,
                    chat_id=settings.telegram_admin_chat_id,
                    message=(
                        f"[APPROVAL NEEDED] {job.bundle_name}\n"
                        f"Reason: {job.approval_reason}\n"
                        "Approve in dashboard: http://127.0.0.1:8787"
                    ),
                )
            return "pending_approval"

        job.status = JobStatus.SEO_PROCESSING
        session.add(
            AuditLog(
                event_type="job_seo_started",
                job_id=job.id,
                message=f"Starting SEO generation for {job.bundle_name}",
            )
        )

    video_path = Path(job.video_path)
    editor_text = job.editor_raw_text

    # #2 Pre-Upload Broadcast Quality Guard (silent audio / black / frozen render protection)
    if (
        settings.enable_quality_guard
        and video_path.is_file()
        and job.approval_reason != "APPROVED"
    ):
        await set_job_progress(redis, job_id, percent=12, stage="Broadcast Quality Guard check")
        qg = await asyncio.to_thread(analyze_broadcast_quality, video_path)
        if not qg.passed:
            async with session_scope(session_factory) as session:
                q_job = (
                    await session.execute(select(VideoJob).where(VideoJob.id == job_id))
                ).scalar_one_or_none()
                if q_job is not None:
                    q_job.status = JobStatus.PENDING_APPROVAL
                    q_job.approval_reason = "QUALITY_GUARD: " + "; ".join(qg.issues)
                    session.add(
                        AuditLog(
                            event_type="quality_guard_held",
                            severity="WARNING",
                            job_id=q_job.id,
                            message=f"Held {q_job.bundle_name}: {q_job.approval_reason}",
                        )
                    )
            await set_job_progress(redis, job_id, percent=14, stage="Held by Broadcast Quality Guard")
            return "pending_approval"

    # #1 & #11 Auto Whisper Speech-to-Text + Bilingual Bangla/English SRT
    srt_path_str = job.srt_path
    bangla_srt_content = ""
    english_srt_content = ""
    if settings.enable_whisper_stt and not editor_text.strip() and video_path.is_file():
        await set_job_progress(redis, job_id, percent=15, stage="Transcribing audio (Whisper)")
        transcript = await transcribe_video(
            video_path,
            openai_api_key=settings.ai_api_key if settings.ai_provider == "openai" else "",
        )
        if transcript and transcript.text:
            editor_text = transcript.text
            if transcript.srt_content:
                bangla_srt_content = transcript.srt_content
                srt_file = video_path.with_suffix(".srt")
                srt_file.write_text(transcript.srt_content, encoding="utf-8")
                srt_path_str = str(srt_file)
                if settings.enable_bilingual_subtitles and transcript.segments:
                    english_srt_content = await translate_segments_to_english_srt(
                        transcript.segments,
                        ai_provider=settings.ai_provider,
                        ai_model=settings.ai_model,
                        ai_api_key=settings.ai_api_key,
                    )
                    if english_srt_content:
                        video_path.with_suffix(".en.srt").write_text(
                            english_srt_content, encoding="utf-8"
                        )

    # #2 Auto Thumbnail frame picker when thumbnail is missing
    thumb_path = Path(job.thumbnail_path) if job.thumbnail_path else None
    if (
        settings.enable_auto_thumbnail
        and video_path.is_file()
        and (thumb_path is None or not thumb_path.is_file())
    ):
        await set_job_progress(redis, job_id, percent=25, stage="Picking sharp thumbnail")
        thumb_path = generate_auto_thumbnail(video_path, video_path.with_suffix(".auto.jpg"))

    # #3 Optional 9:16 Vertical Shorts converter
    shorts_path_str = job.shorts_path
    if settings.enable_auto_shorts and video_path.is_file() and not shorts_path_str:
        await set_job_progress(redis, job_id, percent=35, stage="Rendering 9:16 Short")
        short_out = convert_to_vertical_short(video_path, video_path.with_suffix(".short.mp4"))
        if short_out is not None:
            shorts_path_str = str(short_out)

    # Optional Broadcast -14 LUFS Loudness Normalization (video stream copied, fast!)
    upload_video_path = video_path
    if settings.enable_loudness_normalize and upload_video_path.is_file():
        await set_job_progress(redis, job_id, percent=36, stage="Normalizing loudness (-14 LUFS)")
        upload_video_path = await asyncio.to_thread(
            normalize_broadcast_loudness,
            upload_video_path,
            video_path.with_suffix(".norm.mp4"),
        )

    # Optional GPU hardware optimization for oversized 10-15 GB exports
    if settings.enable_gpu_optimize and upload_video_path.is_file():
        await set_job_progress(redis, job_id, percent=38, stage="GPU Optimizing large video")
        upload_video_path = optimize_video_for_upload(
            upload_video_path,
            video_path.with_suffix(".opt.mp4"),
            min_size_mb=settings.gpu_optimize_min_mb,
        )

    # Optional Cloudflare R2 staging (runs only if user enabled ENABLE_R2_STAGING=true)
    r2_staged_key: str | None = None
    if r2_staging_enabled(settings) and upload_video_path.is_file() and not settings.dry_run:
        await set_job_progress(redis, job_id, percent=42, stage="Staging to Cloudflare R2")
        r2_key = f"staging/{job_id}/{upload_video_path.name}"
        try:
            await asyncio.to_thread(
                upload_file_to_r2,
                local_path=upload_video_path,
                object_key=r2_key,
                bucket=settings.r2_bucket,
                account_id=settings.r2_account_id,
                access_key_id=settings.r2_access_key_id,
                secret_access_key=settings.r2_secret_access_key,
                content_type="video/mp4",
            )
            r2_staged_key = r2_key
        except (OSError, RuntimeError, ValueError) as exc:
            logger.warning("r2_staging_failed_continuing_direct", job_id=job_id, error=str(exc))

    await set_job_progress(redis, job_id, percent=45, stage="Generating AI SEO")
    seo = await generate_seo_metadata(
        editor_text=editor_text,
        fallback_title=job.bundle_name,
        settings=settings,
    )

    async def _report_upload_progress(pct: int, done_mb: float, total_mb: float) -> None:
        mapped = 45 + int((pct / 100) * 53)
        await set_job_progress(
            redis,
            job_id,
            percent=mapped,
            stage=f"Uploading {done_mb:.1f}/{total_mb:.1f} MB ({pct}%)",
        )

    labeled_uploaders = build_uploaders_from_accounts(
        list(active_accounts), settings, route_tag=job.route_tag, on_progress=_report_upload_progress
    )
    labels = [lbl for lbl, _ in labeled_uploaders]
    uploaders = [u for _, u in labeled_uploaders]
    await set_job_progress(
        redis,
        job_id,
        percent=55,
        stage=f"Uploading to {', '.join(labels[:3])}" + ("..." if len(labels) > 3 else ""),
    )

    results = await asyncio.gather(
        *[
            uploader.upload(
                video_path=upload_video_path,
                seo=seo,
                thumbnail_path=thumb_path,
            )
            for uploader in uploaders
        ],
        return_exceptions=True,
    )

    retry_delay = 0
    send_to_dlq = False
    async with session_scope(session_factory) as session:
        result = await session.execute(select(VideoJob).where(VideoJob.id == job_id))
        job = result.scalar_one()
        job.seo_payload = seo.model_dump()
        if thumb_path is not None:
            job.thumbnail_path = str(thumb_path)
        if srt_path_str:
            job.srt_path = srt_path_str
        if shorts_path_str:
            job.shorts_path = shorts_path_str

        failures = 0
        uploaded_urls: list[str] = []
        recorded_platforms: set[Platform] = set()
        for label, uploader, outcome in zip(labels, uploaders, results, strict=True):
            platform = uploader.platform
            if isinstance(outcome, Exception):
                failures += 1
                decision = classify_error_for_retry(outcome, attempt=job.retry_count)
                if decision.send_to_dlq:
                    send_to_dlq = True
                elif decision.should_retry:
                    retry_delay = max(retry_delay, decision.delay_seconds)
                if platform not in recorded_platforms:
                    recorded_platforms.add(platform)
                    session.add(
                        PlatformUpload(
                            job_id=job.id,
                            platform=platform,
                            status=UploadStatus.FAILED,
                            attempts=1,
                            last_error=f"[{label}] {outcome}",
                        )
                    )
            else:
                if outcome.remote_url:
                    uploaded_urls.append(f"{label}: {outcome.remote_url}")
                # #11 Post-upload YouTube Bilingual SRT + Auto First Comment
                if (
                    isinstance(uploader, YouTubeUploader)
                    and not settings.dry_run
                    and outcome.remote_id
                    and not outcome.remote_id.startswith("dryrun_")
                ):
                    try:
                        yt_tok = await uploader._get_access_token()
                        if bangla_srt_content or english_srt_content:
                            await upload_bilingual_subtitles(
                                access_token=yt_tok,
                                video_id=outcome.remote_id,
                                bangla_srt=bangla_srt_content,
                                english_srt=english_srt_content,
                            )
                        if settings.youtube_first_comment_template.strip():
                            await post_youtube_first_comment(
                                access_token=yt_tok,
                                video_id=outcome.remote_id,
                                comment_text=settings.youtube_first_comment_template,
                            )
                    except (OSError, ValueError, RuntimeError) as exc:
                        logger.warning("youtube_post_extras_failed", error=str(exc))
                if platform not in recorded_platforms:
                    recorded_platforms.add(platform)
                    session.add(
                        PlatformUpload(
                            job_id=job.id,
                            platform=platform,
                            status=UploadStatus.SUCCEEDED,
                            remote_id=outcome.remote_id,
                            remote_url=outcome.remote_url,
                            attempts=1,
                        )
                    )

        if failures == 0:
            job.status = JobStatus.COMPLETED
            if r2_staged_key and settings.r2_auto_delete_after_upload:
                try:
                    await asyncio.to_thread(
                        delete_object_from_r2,
                        object_key=r2_staged_key,
                        bucket=settings.r2_bucket,
                        account_id=settings.r2_account_id,
                        access_key_id=settings.r2_access_key_id,
                        secret_access_key=settings.r2_secret_access_key,
                    )
                except (OSError, RuntimeError, ValueError) as exc:
                    logger.warning("r2_auto_delete_failed", key=r2_staged_key, error=str(exc))
            # In LAN Share Copy Mode, auto-delete ONLY the local processing/ copy to save SSD space
            if (
                settings.inbox_ingest_mode == "copy"
                and settings.auto_delete_local_copy_after_upload
            ):
                proc_root = settings.processing_dir.resolve()
                for local_str in (job.video_path, job.metadata_path, job.thumbnail_path):
                    if not local_str:
                        continue
                    try:
                        lp = Path(local_str).resolve()
                        lp.relative_to(proc_root)
                        if lp.is_file():
                            lp.unlink(missing_ok=True)
                    except (OSError, ValueError):
                        pass
        elif send_to_dlq and failures == len(uploaders):
            job.status = JobStatus.DLQ
        elif failures < len(uploaders):
            job.status = JobStatus.PARTIAL_FAILED
        else:
            job.status = JobStatus.FAILED

        session.add(
            AuditLog(
                event_type="job_finished",
                severity="INFO" if failures == 0 else "WARNING",
                job_id=job.id,
                message=f"Job finished ({job.status.value}) across {len(uploaders)} target(s)",
                details={
                    "failures": failures,
                    "dry_run": settings.dry_run,
                    "targets": labels,
                    "urls": uploaded_urls,
                    "next_retry_sec": retry_delay,
                },
            )
        )

    if settings.telegram_bot_token and settings.telegram_admin_chat_id:
        summary = f"[{job.status.value.upper()}] {seo.title}"
        if uploaded_urls:
            summary += "\n" + "\n".join(uploaded_urls)
        await send_telegram_alert(
            bot_token=settings.telegram_bot_token,
            chat_id=settings.telegram_admin_chat_id,
            message=summary,
        )

    await set_job_progress(
        redis,
        job_id,
        percent=100,
        stage="Completed" if job.status == JobStatus.COMPLETED else job.status.value,
    )
    return job.status.value


async def worker_heartbeat(ctx: dict[str, Any]) -> None:
    """Publish a live worker + cluster node heartbeat every 15s into Redis."""
    redis = ctx.get("redis")
    if redis is not None:
        settings = get_settings()
        await redis.set("nvp:heartbeat:worker", datetime.now(UTC).isoformat(), ex=45)
        await publish_worker_heartbeat(
            redis,
            worker_name=settings.cluster_worker_name,
            role=settings.cluster_role,
        )


async def startup(ctx: dict[str, Any]) -> None:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    ctx["engine"] = engine
    ctx["session_factory"] = create_session_factory(engine)
    redis = ctx.get("redis")
    if redis is not None:
        await redis.set("nvp:heartbeat:worker", datetime.now(UTC).isoformat(), ex=45)
        await publish_worker_heartbeat(
            redis,
            worker_name=settings.cluster_worker_name,
            role=settings.cluster_role,
        )
    logger.info("worker_started", environment=settings.environment, dry_run=settings.dry_run)


async def shutdown(ctx: dict[str, Any]) -> None:
    engine = ctx.get("engine")
    if engine is not None:
        await engine.dispose()
    logger.info("worker_stopped")


class WorkerSettings:
    functions = (process_video_job,)
    cron_jobs = (cron(worker_heartbeat, second={0, 15, 30, 45}),)
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(get_settings().redis_url)
    max_jobs = 4
    job_timeout = 7200
