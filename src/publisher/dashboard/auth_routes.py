"""RBAC Login / Logout / Session inspection routes for the local dashboard."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy import select

from publisher.config import Settings, get_settings
from publisher.db.models import AuditLog, DashboardUser
from publisher.db.session import create_engine, create_session_factory, session_scope
from publisher.security.rbac import (
    UserRole,
    sign_session_token,
    verify_password,
    verify_session_token,
)

SESSION_COOKIE = "nvp_session"


class LoginRequest(BaseModel):
    username: str = Field(min_length=2, max_length=64)
    password: str = Field(min_length=4, max_length=128)


def build_auth_router(settings_override: Settings | None = None) -> APIRouter:
    """Create FastAPI router for PBKDF2-SHA256 login and signed cookie sessions."""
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

    @router.post("/api/auth/login")
    async def auth_login(body: LoginRequest, response: Response) -> dict[str, Any]:
        settings = _cfg()
        engine = create_engine(settings.database_url)
        try:
            factory = create_session_factory(engine)
            async with session_scope(factory) as session:
                user = (
                    await session.execute(
                        select(DashboardUser).where(
                            DashboardUser.username == body.username.strip(),
                            DashboardUser.is_active.is_(True),
                        )
                    )
                ).scalar_one_or_none()
                if user is None or not verify_password(body.password, user.password_hash):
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
        return {"ok": True, "username": body.username.strip(), "role": role.value}

    @router.post("/api/auth/logout")
    async def auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(SESSION_COOKIE)
        return {"ok": True}

    return router
