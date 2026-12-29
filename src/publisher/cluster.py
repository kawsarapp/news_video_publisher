"""Multi-PC Distributed Uploader Cluster (Master PC + Helper Worker PCs over Office LAN) (#7)."""

from __future__ import annotations

import json
import platform
import socket
from datetime import UTC, datetime
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from publisher.media.gpu_optimizer import detect_hardware_encoder

logger = structlog.get_logger(__name__)

WORKER_HEARTBEAT_PREFIX = "nvp:cluster:worker:"
WORKER_TTL_SECONDS = 45


def get_local_lan_ip() -> str:
    """Detect this PC's Office LAN IPv4 address (falls back to 127.0.0.1 offline)."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.connect(("8.8.8.8", 80))
            return str(sock.getsockname()[0])
        finally:
            sock.close()
    except OSError:
        return "127.0.0.1"


def get_worker_node_name(custom_name: str = "") -> str:
    return custom_name.strip() or socket.gethostname() or "worker-pc"


async def publish_worker_heartbeat(
    redis: Redis,
    *,
    worker_name: str = "",
    role: str = "standalone",
    active_job_id: str = "",
) -> dict[str, Any]:
    """Publish this PC's live worker heartbeat (OS, GPU, LAN IP, active job) into Redis."""
    node = get_worker_node_name(worker_name)
    payload = {
        "worker_name": node,
        "role": role,
        "os": platform.system(),
        "os_release": platform.release(),
        "gpu_encoder": detect_hardware_encoder(),
        "lan_ip": get_local_lan_ip(),
        "active_job_id": active_job_id,
        "last_seen": datetime.now(UTC).isoformat(),
    }
    try:
        await redis.set(
            f"{WORKER_HEARTBEAT_PREFIX}{node}",
            json.dumps(payload),
            ex=WORKER_TTL_SECONDS,
        )
    except (OSError, RedisError):
        pass
    return payload


async def list_cluster_workers(redis_url: str) -> list[dict[str, Any]]:
    """List all active Master & Helper Worker PCs currently connected to the shared Redis."""
    workers: list[dict[str, Any]] = []
    try:
        redis = Redis.from_url(redis_url, socket_connect_timeout=2)
        try:
            keys = await redis.keys(f"{WORKER_HEARTBEAT_PREFIX}*")
            if keys:
                vals = await redis.mget(keys)
                for raw in vals:
                    if not raw:
                        continue
                    try:
                        text = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                        workers.append(json.loads(text))
                    except (ValueError, UnicodeDecodeError):
                        continue
        finally:
            await redis.aclose()
    except (OSError, RedisError):
        return []

    workers.sort(key=lambda w: str(w.get("worker_name", "")))
    return workers


def build_helper_join_config(
    *,
    master_ip: str,
    pg_port: int = 54332,
    redis_port: int = 6379,
    db_password: str = "db",
    redis_password: str = "",
    shared_inbox_dir: str = "",
    worker_name: str = "",
) -> dict[str, str]:
    """Build `.env` key overrides for a Helper Worker PC joining the Master PC over Office LAN."""
    clean_ip = master_ip.strip()
    if not clean_ip:
        raise ValueError("Master PC LAN IP is required (e.g. 192.168.1.10).")
    redis_auth = f":{redis_password}@" if redis_password.strip() else ""
    updates = {
        "DATABASE_URL": f"postgresql+asyncpg://db:{db_password}@{clean_ip}:{pg_port}/db",
        "REDIS_URL": f"redis://{redis_auth}{clean_ip}:{redis_port}/0",
        "CLUSTER_ROLE": "worker",
        "CLUSTER_WORKER_NAME": get_worker_node_name(worker_name),
        "INBOX_INGEST_MODE": "copy",
    }
    if shared_inbox_dir.strip():
        updates["INBOX_DIR"] = shared_inbox_dir.strip()
    return updates
