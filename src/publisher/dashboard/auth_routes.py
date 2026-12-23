"""Full Auth Suite: Register, Login, Logout, Forgot Password & Reset Password with Audit Logs."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from publisher.config import Settings, get_settings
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


def build_auth_router(settings_override: Settings | None = None) -> APIRouter:
    """Create FastAPI router for Register, Login, Forgot/Reset Password & signed sessions."""
    router = APIRouter()

    def _cfg() -> Settings:
        return settings_override or get_settings()

    @router.get("/api/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        settings = _cfg()
        if not settings.dashboard_auth_enabled:
            return {
                "auth_enabled": False,
                "authenticated": True,
                "username": "local_admin",
                "role": UserRole.ADMIN.value,
            }

        token = request.cookies.get(SESSION_COOKIE, "")
        parsed = verify_session_token(token, settings.dashboard_session_secret)
        if parsed is None:
            return {
                "auth_enabled": True,
                "authenticated": False,
                "username": "",
                "role": "",
            }
        username, role = parsed
        return {
            "auth_enabled": True,
            "authenticated": True,
            "username": username,
            "role": role.value,
        }

    @router.post("/api/auth/register")
    async def auth_register(body: RegisterRequest, response: Response) -> dict[str, Any]:
        """Register a new dashboard user (first user automatically becomes admin, rest editor)."""
        settings = _cfg()
        clean_user = body.username.strip()
        clean_email = body.email.strip().lower() or None

        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                exists = (
                    await session.execute(
                        select(DashboardUser.id).where(DashboardUser.username == clean_user)
                    )
                ).scalar_one_or_none()
                if exists is not None:
                    raise HTTPException(status_code=409, detail="Username already exists")

                total_users = (
                    await session.execute(select(func.count(DashboardUser.id)))
                ).scalar_one()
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

        token = sign_session_token(clean_user, assigned_role, settings.dashboard_session_secret)
        response.set_cookie(
            key=SESSION_COOKIE,
            value=token,
            httponly=True,
            samesite="lax",
            max_age=86400 * 7,
        )
        return {"ok": True, "username": clean_user, "role": assigned_role.value}

    @router.post("/api/auth/login")
    async def auth_login(body: LoginRequest, response: Response) -> dict[str, Any]:
        settings = _cfg()
        clean_user = body.username.strip()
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
                token = sign_session_token(user.username, role, settings.dashboard_session_secret)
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
    async def auth_forgot_password(body: ForgotPasswordRequest) -> dict[str, Any]:
        """Generate a 15-minute single-use password reset code and notify Admin Telegram."""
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
    async def auth_reset_password(body: ResetPasswordRequest) -> dict[str, Any]:
        """Verify 15-minute reset code and update password with PBKDF2-SHA256."""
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
