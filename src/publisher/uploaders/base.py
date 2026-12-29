"""Abstract uploader interface and safe dry-run implementation."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path

import structlog

from publisher.ai.schemas import SEOOutput
from publisher.db.models import Platform

logger = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class UploadResult:
    platform: Platform
    remote_id: str
    remote_url: str | None = None


class BaseUploader(ABC):
    """Contract for YouTube, Facebook, TikTok, X, and R2 uploaders."""

    platform: Platform

    @abstractmethod
    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        """Upload video and metadata to the target platform."""


class DryRunUploader(BaseUploader):
    """Safe simulator used when DRY_RUN=true (no external API calls)."""

    def __init__(self, platform: Platform) -> None:
        self.platform = platform

    async def upload(
        self,
        *,
        video_path: Path,
        seo: SEOOutput,
        thumbnail_path: Path | None = None,
    ) -> UploadResult:
        fake_id = f"dryrun-{self.platform.value}-{video_path.stem}"
        logger.info(
            "dry_run_upload_simulated",
            platform=self.platform.value,
            video=video_path.name,
            title=seo.title,
            thumbnail=thumbnail_path.name if thumbnail_path else None,
            fake_id=fake_id,
        )
        return UploadResult(
            platform=self.platform,
            remote_id=fake_id,
            remote_url=None,
        )
