"""Cross-platform 1-click Auto-Heal & Reconnect engine (Linux, macOS, and Windows)."""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, Base
from publisher.db.session import create_engine, create_session_factory, session_scope

logger = structlog.get_logger(__name__)


def _sync_ddev_pg_port_if_needed(project_root: Path) -> str | None:
    ddev_bin = shutil.which("ddev")
    if not ddev_bin or not (project_root / ".ddev" / "config.yaml").is_file():
        return None
    proc = subprocess.run(
        [ddev_bin, "describe"],
        cwd=str(project_root),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    match = re.search(r"db:5432\s*->\s*127\.0\.0\.1:(\d+)", proc.stdout)
    if not match:
        return None
    pg_port = match.group(1)
    env_path = project_root / ".env"
    if env_path.is_file():
        content = env_path.read_text(encoding="utf-8")
        updated = re.sub(
            r"DATABASE_URL=postgresql\+asyncpg://db:db@127\.0\.0\.1:\d+/db",
            f"DATABASE_URL=postgresql+asyncpg://db:db@127.0.0.1:{pg_port}/db",
            content,
        )
        if updated != content:
            env_path.write_text(updated, encoding="utf-8")
    return pg_port


def _try_start_containers(project_root: Path) -> tuple[bool, str]:
    """Ensure PostgreSQL & Redis containers are running (supports both DDEV and Windows Docker)."""
    ddev_bin = shutil.which("ddev")
    docker_bin = shutil.which("docker")

    if ddev_bin and (project_root / ".ddev" / "config.yaml").is_file():
        proc = subprocess.run(
            [ddev_bin, "start"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        if proc.returncode == 0:
            port = _sync_ddev_pg_port_if_needed(project_root)
            return True, f"DDEV started (PostgreSQL port: {port or 'default'})"
        return False, f"ddev start failed: {(proc.stderr or proc.stdout).strip()[:200]}"

    win_compose = project_root / "docker-compose.windows.yml"
    if docker_bin and win_compose.is_file():
        proc = subprocess.run(
            [docker_bin, "compose", "-f", str(win_compose), "up", "-d"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=120,
            check=False,
        )
        if proc.returncode == 0:
            return True, "Docker Compose (PostgreSQL 16 + Redis 7) started"
        return False, f"docker compose failed: {(proc.stderr or proc.stdout).strip()[:200]}"

    return False, "Neither DDEV nor Docker Compose found in PATH"


async def run_auto_heal(project_root: Path, settings: Settings | None = None) -> dict[str, Any]:
    """Automatically repair directories, DB/Redis containers, schema migrations, and connections."""
    steps: list[dict[str, Any]] = []
    cfg = settings or get_settings()

    # Step 1: Ensure all local runtime folders exist
    cfg.ensure_directories()
    for extra in ("data/thumbnails", "data/fonts", "data/templates", "secrets/accounts"):
        (project_root / extra).mkdir(parents=True, exist_ok=True)
    steps.append({"step": "Runtime Directories", "ok": True, "detail": "All required folders verified"})

    # Step 2: Check PostgreSQL; if offline, attempt automatic container start
    pg_ok = False
    engine = create_engine(cfg.database_url)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("SELECT 1"))
        pg_ok = True
        steps.append({"step": "PostgreSQL Connection", "ok": True, "detail": "Already online"})
    except (OSError, SQLAlchemyError):
        ok_start, msg = await asyncio.to_thread(_try_start_containers, project_root)
        steps.append({"step": "Container Auto-Start", "ok": ok_start, "detail": msg})
        cfg = get_settings()
    finally:
        await engine.dispose()

    # Step 3: Run idempotent DB schema init/migration
    engine = create_engine(cfg.database_url)
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
            await conn.execute(
                text("ALTER TABLE video_jobs ALTER COLUMN file_size_bytes TYPE BIGINT")
            )
        pg_ok = True
        steps.append({"step": "PostgreSQL Schema", "ok": True, "detail": "Tables & BIGINT verified"})
    except (OSError, SQLAlchemyError) as exc:
        steps.append({"step": "PostgreSQL Schema", "ok": False, "detail": str(exc)[:180]})
    finally:
        await engine.dispose()

    # Step 4: Verify Redis queue connectivity
    redis_ok = False
    try:
        redis = Redis.from_url(cfg.redis_url, socket_connect_timeout=3)
        await redis.ping()
        await redis.aclose()
        redis_ok = True
        steps.append({"step": "Redis 7 Queue", "ok": True, "detail": "Connected & responding (PONG)"})
    except (OSError, RedisError) as exc:
        steps.append({"step": "Redis 7 Queue", "ok": False, "detail": str(exc)[:180]})

    # Step 5: Record audit log if DB is online
    if pg_ok:
        engine = create_engine(cfg.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                session.add(
                    AuditLog(
                        event_type="system_auto_heal",
                        severity="INFO" if (pg_ok and redis_ok) else "WARNING",
                        actor="dashboard",
                        message=f"Auto-heal completed (pg_ok={pg_ok}, redis_ok={redis_ok})",
                        details={"steps": steps},
                    )
                )
        finally:
            await engine.dispose()

    logger.info("system_auto_heal_finished", pg_ok=pg_ok, redis_ok=redis_ok)
    return {"ok": pg_ok and redis_ok, "steps": steps}
