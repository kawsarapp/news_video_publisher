"""SQLAlchemy 2.0 async models optimized for high-volume newsroom publishing."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from enum import StrEnum

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def _utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    pass


class JobStatus(StrEnum):
    PENDING = "pending"
    VALIDATING = "validating"
    QUARANTINED = "quarantined"
    PENDING_APPROVAL = "pending_approval"
    SEO_PROCESSING = "seo_processing"
    READY = "ready"
    UPLOADING = "uploading"
    COMPLETED = "completed"
    PARTIAL_FAILED = "partial_failed"
    FAILED = "failed"
    DLQ = "dlq"
    PAUSED = "paused"


class Platform(StrEnum):
    YOUTUBE = "youtube"
    FACEBOOK = "facebook"
    TIKTOK = "tiktok"
    X = "x"
    INSTAGRAM = "instagram"
    TELEGRAM_CHANNEL = "telegram_channel"
    R2_ARCHIVE = "r2_archive"


class UploadStatus(StrEnum):
    PENDING = "pending"
    UPLOADING = "uploading"
    SUCCEEDED = "succeeded"
    FAILED = "failed"
    SKIPPED = "skipped"


class VideoJob(Base):
    """Represents one exported news video bundle entering the pipeline."""

    __tablename__ = "video_jobs"
    __table_args__ = (
        Index("ix_video_jobs_status_created", "status", "created_at"),
        Index("ix_video_jobs_status_updated", "status", "updated_at"),
        Index("ix_video_jobs_priority_created", "priority", "created_at"),
        Index("ix_video_jobs_created_at", "created_at"),
        Index("ix_video_jobs_route_tag", "route_tag"),
        Index("ix_video_jobs_sha256", "sha256_hash", unique=True),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    bundle_name: Mapped[str] = mapped_column(String(255), nullable=False)
    video_path: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    thumbnail_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    sha256_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    file_size_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)

    editor_raw_text: Mapped[str] = mapped_column(Text, nullable=False, default="")
    seo_payload: Mapped[dict | None] = mapped_column(JSONB, nullable=True)

    status: Mapped[JobStatus] = mapped_column(
        Enum(JobStatus, name="job_status"), default=JobStatus.PENDING, nullable=False
    )
    priority: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    route_tag: Mapped[str] = mapped_column(String(64), default="all", nullable=False)
    editor_name: Mapped[str] = mapped_column(String(100), default="default_editor", nullable=False)
    approval_reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    scheduled_for: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    shorts_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    srt_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    error_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    uploads: Mapped[list[PlatformUpload]] = relationship(
        back_populates="job", cascade="all, delete-orphan"
    )


class PlatformUpload(Base):
    """Tracks per-platform upload state independently for parallel retries."""

    __tablename__ = "platform_uploads"
    __table_args__ = (
        UniqueConstraint("job_id", "platform", name="uq_job_platform"),
        Index("ix_platform_uploads_status", "platform", "status"),
        Index("ix_platform_uploads_plat_stat_time", "platform", "status", "created_at"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    job_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("video_jobs.id", ondelete="CASCADE"), nullable=False
    )
    platform: Mapped[Platform] = mapped_column(Enum(Platform, name="platform_name"), nullable=False)
    status: Mapped[UploadStatus] = mapped_column(
        Enum(UploadStatus, name="upload_status"), default=UploadStatus.PENDING, nullable=False
    )
    remote_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    remote_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    views_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    likes_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    comments_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )

    job: Mapped[VideoJob] = relationship(back_populates="uploads")


class AuditLog(Base):
    """Append-only security and operational audit trail."""

    __tablename__ = "audit_logs"
    __table_args__ = (
        Index("ix_audit_logs_event_time", "event_type", "created_at"),
        Index("ix_audit_logs_created_at", "created_at"),
        Index("ix_audit_logs_job_id", "job_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    event_type: Mapped[str] = mapped_column(String(100), nullable=False)
    severity: Mapped[str] = mapped_column(String(20), nullable=False, default="INFO")
    job_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    actor: Mapped[str] = mapped_column(String(100), nullable=False, default="system")
    message: Mapped[str] = mapped_column(Text, nullable=False)
    details: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class ConnectedAccount(Base):
    """Persistent multi-channel / multi-page accounts (YouTube, Facebook, TikTok, X).

    Actual OAuth tokens are stored on disk in gitignored `secrets/accounts/<id>.json`
    with `chmod 600`, never exposed in dashboard API responses.
    """

    __tablename__ = "connected_accounts"
    __table_args__ = (
        UniqueConstraint("platform", "external_id", name="uq_platform_external_id"),
        Index("ix_connected_accounts_active", "platform", "is_active"),
    )

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    platform: Mapped[Platform] = mapped_column(
        Enum(Platform, name="platform_name"), nullable=False
    )
    account_name: Mapped[str] = mapped_column(String(255), nullable=False)
    external_id: Mapped[str] = mapped_column(String(255), nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    privacy_status: Mapped[str] = mapped_column(String(32), default="unlisted", nullable=False)
    route_tag: Mapped[str] = mapped_column(String(64), default="all", nullable=False)
    description_footer: Mapped[str] = mapped_column(Text, default="", nullable=False)
    playlist_map: Mapped[dict | None] = mapped_column(JSONB, nullable=True)
    logo_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    credentials_path: Mapped[str] = mapped_column(Text, nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )


class DashboardUser(Base):
    """Role-Based Access Control (RBAC) user account with Register/Login/Forgot-Password."""

    __tablename__ = "dashboard_users"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    username: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    email: Mapped[str | None] = mapped_column(String(255), nullable=True, index=True)
    role: Mapped[str] = mapped_column(String(20), default="editor", nullable=False)
    password_hash: Mapped[str] = mapped_column(Text, nullable=False)
    reset_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    reset_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class YouTubeQuotaProject(Base):
    """Multi-project Google Cloud OAuth quota pool for 500-700+ videos/day failover."""

    __tablename__ = "youtube_quota_projects"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    name: Mapped[str] = mapped_column(String(120), unique=True, nullable=False)
    secret_path: Mapped[str] = mapped_column(Text, nullable=False)
    daily_limit_units: Mapped[int] = mapped_column(Integer, default=10000, nullable=False)
    used_units_today: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_date: Mapped[str] = mapped_column(String(16), default="", nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, nullable=False
    )


class AdminTwoFactorConfig(Base):
    """Admin 2FA configuration (Pure-Python TOTP Authenticator App or Telegram 6-Digit OTP)."""

    __tablename__ = "admin_two_factor_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    is_enabled: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    method: Mapped[str] = mapped_column(String(20), default="off", nullable=False)  # off | totp | telegram
    totp_secret: Mapped[str | None] = mapped_column(String(64), nullable=True)
    otp_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    otp_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_utcnow, onupdate=_utcnow, nullable=False
    )
