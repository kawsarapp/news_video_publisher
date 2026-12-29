"""Application configuration backed by Pydantic v2 Settings."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime settings loaded from environment variables or `.env`."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # Safety & environment
    dry_run: bool = Field(default=True, description="Keep True until fully verified.")
    environment: Literal["development", "staging", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # High-speed datastore & queue (matches DDEV defaults)
    database_url: str = "postgresql+asyncpg://db:db@127.0.0.1:5432/db"
    redis_url: str = "redis://127.0.0.1:6379/0"

    # Directories & Office LAN / Network Share Ingest
    inbox_dir: Path = Path("./data/inbox")
    inbox_ingest_mode: Literal["move", "copy", "direct"] = "move"
    auto_delete_local_copy_after_upload: bool = True
    enable_local_auto_delete: bool = True
    max_local_storage_gb: float = Field(default=100.0, ge=1.0, le=5000.0)
    local_retention_hours: float = Field(default=24.0, ge=0.0, le=720.0)
    network_share_stability_seconds: float = Field(default=8.0, ge=2.0, le=60.0)
    processing_dir: Path = Path("./data/processing")
    completed_dir: Path = Path("./data/completed")
    quarantine_dir: Path = Path("./data/quarantine")
    log_dir: Path = Path("./data/logs")
    backup_dir: Path = Path("./data/backups")

    # Security limits
    max_video_size_mb: int = Field(default=20480, ge=1, le=51200)
    max_image_size_mb: int = Field(default=15, ge=1, le=100)
    max_text_size_kb: int = Field(default=64, ge=1, le=1024)
    file_stability_seconds: float = Field(default=3.0, ge=0.5, le=60.0)
    max_daily_uploads: int = Field(default=1000, ge=1, le=10000)

    # AI SEO settings
    ai_provider: Literal["gemini", "openai", "disabled"] = "gemini"
    ai_model: str = "gemini-2.0-flash"
    ai_api_key: str = ""
    ai_timeout_seconds: float = Field(default=25.0, ge=5.0, le=120.0)

    # Telegram notifications & kill switch
    telegram_bot_token: str = ""
    telegram_admin_chat_id: str = ""

    # Cloudflare R2 (optional — enable only if user wants R2 staging/backup)
    enable_r2_staging: bool = False
    r2_auto_delete_after_upload: bool = True
    r2_account_id: str = ""
    r2_bucket: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_backup_bucket: str = ""

    # Platform Uploader Credentials
    youtube_client_secret_path: str = ""
    youtube_token_path: str = ""
    youtube_privacy_status: Literal["private", "unlisted", "public"] = "unlisted"
    facebook_page_id: str = ""
    facebook_page_access_token: str = ""
    tiktok_access_token: str = ""
    x_api_key: str = ""
    telegram_channel_id: str = ""

    # P2 / P3 Automation Toggles
    enable_whisper_stt: bool = True
    enable_auto_thumbnail: bool = True
    enable_auto_shorts: bool = False
    enable_gpu_optimize: bool = False
    gpu_optimize_min_mb: int = Field(default=500, ge=50, le=20480)
    enable_compliance_approval: bool = True
    enable_quality_guard: bool = True
    enable_loudness_normalize: bool = False
    enable_bilingual_subtitles: bool = True
    drip_interval_minutes: int = Field(default=0, ge=0, le=240)
    youtube_first_comment_template: str = ""
    cluster_role: Literal["standalone", "master", "worker"] = "standalone"
    cluster_worker_name: str = ""
    enable_admin_2fa: bool = False
    dashboard_auth_enabled: bool = True
    dashboard_session_secret: str = "change-me-in-production"

    def ensure_directories(self) -> None:
        """Create required pipeline directories if missing."""
        for directory in (
            self.inbox_dir,
            self.processing_dir,
            self.completed_dir,
            self.quarantine_dir,
            self.log_dir,
            self.backup_dir,
        ):
            if not directory.is_dir():
                directory.mkdir(parents=True, exist_ok=True)


def get_settings() -> Settings:
    """Return a freshly loaded Settings instance."""
    return Settings()
