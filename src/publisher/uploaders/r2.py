"""Cloudflare R2 (S3-compatible) uploader & backup helper.

Uses boto3 lazily when installed/configured so Phase 1/2 stays lightweight.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import structlog

logger = structlog.get_logger(__name__)


def build_r2_endpoint_url(account_id: str) -> str:
    """Return the official Cloudflare R2 S3-compatible endpoint URL."""
    cleaned = account_id.strip()
    if not cleaned:
        raise ValueError("R2 account_id is required.")
    return f"https://{cleaned}.r2.cloudflarestorage.com"


def _create_s3_client(
    *,
    account_id: str,
    access_key_id: str,
    secret_access_key: str,
) -> Any:
    import boto3  # type: ignore[import-not-found]

    return boto3.client(
        "s3",
        endpoint_url=build_r2_endpoint_url(account_id),
        aws_access_key_id=access_key_id,
        aws_secret_access_key=secret_access_key,
        region_name="auto",
    )


def upload_file_to_r2(
    *,
    local_path: Path,
    object_key: str,
    bucket: str,
    account_id: str,
    access_key_id: str,
    secret_access_key: str,
    content_type: str | None = None,
) -> str:
    """Upload a local video or encrypted backup archive to Cloudflare R2."""
    if not local_path.is_file():
        raise FileNotFoundError(f"File not found: {local_path}")
    if not bucket:
        raise ValueError("R2 bucket name is required.")

    client = _create_s3_client(
        account_id=account_id,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
    )
    extra_args = {"ContentType": content_type} if content_type else {}
    client.upload_file(str(local_path), bucket, object_key, ExtraArgs=extra_args or None)
    logger.info("r2_upload_succeeded", bucket=bucket, key=object_key, bytes=local_path.stat().st_size)
    return object_key


def delete_object_from_r2(
    *,
    object_key: str,
    bucket: str,
    account_id: str,
    access_key_id: str,
    secret_access_key: str,
) -> None:
    """Delete a temporary object from R2 (keeps storage under the 10 GB free tier)."""
    client = _create_s3_client(
        account_id=account_id,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
    )
    client.delete_object(Bucket=bucket, Key=object_key)
    logger.info("r2_object_deleted", bucket=bucket, key=object_key)
