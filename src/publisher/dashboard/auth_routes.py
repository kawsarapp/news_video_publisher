"""Full Auth Suite: Register, Login, Logout, Forgot Password & Reset Password with Audit Logs."""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from collections import defaultdict, deque
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from publisher.config import Settings, get_settings
from publisher.dashboard.accounts_routes import _upsert_env_key
from publisher.db.models import AuditLog, DashboardUser
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.notifications.telegram import send_telegram_alert
from publisher.security.rbac import (
    UserRole,
    hash_password,
    sign_session_token,
    verify_password,
    verify_session_token,
)

SESSION_COOKIE = "nvp_session"
PROJECT_ROOT = Path(__file__).resolve().parents[3]
_DEFAULT_SECRET = "change-me-in-production"
_AUTH_RATE_BUCKETS: dict[str, deque[float]] = defaultdict(deque)
_AUTH_RATE_LIMIT = 10
_AUTH_RATE_WINDOW_SEC = 60.0


def _enforce_auth_rate_limit(request: Request, action: str) -> None:
    """In-memory brute-force protection (max 10 attempts per 60s per client IP)."""
    client_ip = request.client.host if request.client else "127.0.0.1"
    key = f"{action}:{client_ip}"
    now = time.monotonic()
    bucket = _AUTH_RATE_BUCKETS[key]
    while bucket and (now - bucket[0]) > _AUTH_RATE_WINDOW_SEC:
        bucket.popleft()
    if len(bucket) >= _AUTH_RATE_LIMIT:
        raise HTTPException(
            status_code=429,
            detail="Too many authentication attempts. Wait 60 seconds and try again.",
        )
    bucket.append(now)


class RegisterRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    email: str = Field(default="", max_length=255)
    password: str = Field(min_length=6, max_length=128)


class LoginRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=4, max_length=128)


class ForgotPasswordRequest(BaseModel):
    username_or_email: str = Field(min_length=2, max_length=255)


class ResetPasswordRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    reset_code: str = Field(min_length=6, max_length=64)
    new_password: str = Field(min_length=6, max_length=128)


def _hash_reset_code(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def _resolve_session_secret(settings: Settings, *, auto_persist: bool = False) -> str:
    """Ensure every installed PC gets its own unique cryptographic signing secret."""
    secret = settings.dashboard_session_secret
    if secret and secret != _DEFAULT_SECRET:
        return secret
    if auto_persist:
        new_secret = secrets.token_hex(32)
        env_path = PROJECT_ROOT / ".env"
        if env_path.is_file():
            _upsert_env_key(env_path, "DASHBOARD_SESSION_SECRET", new_secret)
        os.environ["DASHBOARD_SESSION_SECRET"] = new_secret
        return new_secret
    return secret or _DEFAULT_SECRET


def build_auth_router(settings_override: Settings | None = None) -> APIRouter:
    """Create FastAPI router for Register, Login, Forgot/Reset Password & signed sessions."""
    router = APIRouter()

    def _cfg() -> Settings:
        return settings_override or get_settings()

    @router.get("/api/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        settings = _cfg()
        user_count = 0
        db_ok = True
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                user_count = int(
                    (await session.execute(select(func.count(DashboardUser.id)))).scalar_one()
                )
        except (OSError, SQLAlchemyError):
            db_ok = False
        finally:
            await engine.dispose()

        needs_setup = db_ok and user_count == 0
        if not settings.dashboard_auth_enabled:
            return {
                "auth_enabled": False,
                "authenticated": True,
                "needs_setup": needs_setup,
                "user_count": user_count,
                "db_ok": db_ok,
                "username": "local_admin",
                "role": UserRole.ADMIN.value,
            }

        token = request.cookies.get(SESSION_COOKIE, "")
        parsed = verify_session_token(token, _resolve_session_secret(settings))
        if parsed is None:
            return {
                "auth_enabled": True,
                "authenticated": False,
                "needs_setup": needs_setup,
                "user_count": user_count,
                "db_ok": db_ok,
                "username": "",
                "role": "",
            }
        username, role = parsed
        return {
            "auth_enabled": True,
            "authenticated": True,
            "needs_setup": needs_setup,
            "user_count": user_count,
            "db_ok": db_ok,
            "username": username,
            "role": role.value,
        }

    @router.post("/api/auth/register")
    async def auth_register(
        body: RegisterRequest, request: Request, response: Response
    ) -> dict[str, Any]:
        """Register a new dashboard user (first user becomes admin; subsequent require admin)."""
        _enforce_auth_rate_limit(request, "register")
        settings = _cfg()
        clean_user = body.username.strip()
        clean_email = body.email.strip().lower() or None

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                total_users = (
                    await session.execute(select(func.count(DashboardUser.id)))
                ).scalar_one()

                # Once initial Admin exists, only an authenticated Admin can register more users
                if total_users > 0 and settings.dashboard_auth_enabled:
                    caller_tok = request.cookies.get(SESSION_COOKIE, "")
                    parsed = verify_session_token(caller_tok, _resolve_session_secret(settings))
                    if parsed is None or parsed[1] != UserRole.ADMIN:
                        raise HTTPException(
                            status_code=403,
                            detail="Only an authenticated Admin can register additional accounts.",
                        )

                exists = (
                    await session.execute(
                        select(DashboardUser.id).where(DashboardUser.username == clean_user)
                    )
                ).scalar_one_or_none()
                if exists is not None:
                    raise HTTPException(status_code=409, detail="Username already exists")

                assigned_role = UserRole.ADMIN if total_users == 0 else UserRole.EDITOR

                user = DashboardUser(
                    username=clean_user,
                    email=clean_email,
                    role=assigned_role.value,
                    password_hash=hash_password(body.password),
                    is_active=True,
                )
                session.add(user)
                session.add(
                    AuditLog(
                        event_type="user_registered",
                        actor=clean_user,
                        message=f"Registered new {assigned_role.value} account: {clean_user}",
                    )
                )
        finally:
            await engine.dispose()

        signing_secret = _resolve_session_secret(settings, auto_persist=True)
        token = sign_session_token(clean_user, assigned_role, signing_secret)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=86400 * 7,
        )
        return {
            "ok": True,
            "username": clean_user,
            "role": assigned_role.value,
            "first_admin": total_users == 0,
        }

    @router.post("/api/auth/login")
    async def auth_login(
        body: LoginRequest, request: Request, response: Response
    ) -> dict[str, Any]:
        _enforce_auth_rate_limit(request, "login")
        settings = _cfg()
        clean_user = body.username.strip()
        signing_secret = _resolve_session_secret(settings)
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                user = (
                    await session.execute(
                        select(DashboardUser).where(
                            DashboardUser.username == clean_user,
                            DashboardUser.is_active.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if user is None or not verify_password(body.password, user.password_hash):
                    session.add(
                        AuditLog(
                            event_type="dashboard_login_failed",
                            severity="WARNING",
                            actor=clean_user,
                            message=f"Failed login attempt for username: {clean_user}",
                        )
                    )
                    raise HTTPException(status_code=401, detail="Invalid username or password")

                role = UserRole(user.role)
                token = sign_session_token(user.username, role, signing_secret)
                session.add(
                    AuditLog(
                        event_type="dashboard_login",
                        actor=user.username,
                        message=f"User {user.username} ({role.value}) logged in",
                    )
                )
        finally:
            await engine.dispose()

        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=86400 * 7,
        )
        return {"ok": True, "username": clean_user, "role": role.value}

    @router.post("/api/auth/forgot-password")
    async def auth_forgot_password(body: ForgotPasswordRequest, request: Request) -> dict[str, Any]:
        """Generate a 15-minute single-use password reset code and notify Admin Telegram."""
        _enforce_auth_rate_limit(request, "forgot")
        settings = _cfg()
        lookup = body.username_or_email.strip()
        reset_code = f"{secrets.randbelow(900000) + 100000}"
        expires = datetime.now(UTC) + timedelta(minutes=15)
        found_username = ""

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                user = (
                    await session.execute(
                        select(DashboardUser).where(
                            (DashboardUser.username == lookup)
                            | (DashboardUser.email == lookup.lower())
                        )
                    )
                ).scalar_one_or_none()
                if user is None:
                    raise HTTPException(status_code=404, detail="Account not found")

                found_username = user.username
                user.reset_token_hash = _hash_reset_code(reset_code)
                user.reset_expires_at = expires
                session.add(
                    AuditLog(
                        event_type="password_reset_requested",
                        severity="WARNING",
                        actor=user.username,
                        message=f"Password reset code generated for {user.username} (expires in 15m)",
                    )
                )
        finally:
            await engine.dispose()

        sent_telegram = False
        if settings.telegram_bot_token and settings.telegram_admin_chat_id:
            sent_telegram = await send_telegram_alert(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_admin_chat_id,
                message=(
                    f"[PASSWORD RESET] User: {found_username}\n"
                    f"One-time code (valid 15 min): {reset_code}"
                ),
            )

        # On localhost-only dev without Telegram configured, return code directly to local screen
        payload: dict[str, Any] = {
            "ok": True,
            "username": found_username,
            "delivered_via": "telegram" if sent_telegram else "local_console",
        }
        if not sent_telegram:
            payload["local_reset_code"] = reset_code
        return payload

    @router.post("/api/auth/reset-password")
    async def auth_reset_password(body: ResetPasswordRequest, request: Request) -> dict[str, Any]:
        """Verify 15-minute reset code and update password with PBKDF2-SHA256."""
        _enforce_auth_rate_limit(request, "reset")
        settings = _cfg()
        clean_user = body.username.strip()
        provided_hash = _hash_reset_code(body.reset_code)
        now = datetime.now(UTC)

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                user = (
                    await session.execute(
                        select(DashboardUser).where(DashboardUser.username == clean_user)
                    )
                ).scalar_one_or_none()
                if (
                    user is None
                    or not user.reset_token_hash
                    or not user.reset_expires_at
                    or user.reset_expires_at < now
                    or not hmac.compare_digest(user.reset_token_hash, provided_hash)
                ):
                    session.add(
                        AuditLog(
                            event_type="password_reset_failed",
                            severity="WARNING",
                            actor=clean_user,
                            message=f"Invalid or expired password reset attempt for {clean_user}",
                        )
                    )
                    raise HTTPException(status_code=400, detail="Invalid or expired reset code")

                user.password_hash = hash_password(body.new_password)
                user.reset_token_hash = None
                user.reset_expires_at = None
                session.add(
                    AuditLog(
                        event_type="password_reset_completed",
                        severity="INFO",
                        actor=user.username,
                        message=f"Password successfully reset for {user.username}",
                    )
                )
        finally:
            await engine.dispose()
        return {"ok": True, "username": clean_user}

    @router.post("/api/auth/logout")
    async def auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE)
        return {"ok": True}

    return router
