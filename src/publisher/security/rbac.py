"""Role-Based Access Control (RBAC) for Newsroom Dashboard (Editor / Chief / Admin)."""

from __future__ import annotations

import hashlib
import hmac
import secrets
from enum import StrEnum


class UserRole(StrEnum):
    EDITOR = "editor"  # Upload videos & view own queue
    CHIEF = "chief"  # Edit SEO & approve sensitive news
    ADMIN = "admin"  # Full control: API keys, kill switch, delete


ROLE_RANK = {
    UserRole.EDITOR: 1,
    UserRole.CHIEF: 2,
    UserRole.ADMIN: 3,
}


def hash_password(password: str, *, salt: str | None = None) -> str:
    """Hash a password using PBKDF2-HMAC-SHA256 (stdlib, 200k iterations)."""
    used_salt = salt or secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), used_salt.encode("utf-8"), 200_000)
    return f"pbkdf2_sha256${used_salt}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    """Constant-time password verification."""
    parts = stored_hash.split("$")
    if len(parts) != 3 or parts[0] != "pbkdf2_sha256":
        return False
    expected = hash_password(password, salt=parts[1])
    return hmac.compare_digest(expected, stored_hash)


def sign_session_token(username: str, role: UserRole, secret_key: str) -> str:
    """Create a signed stateless session token (`username:role:hmac`)."""
    payload = f"{username}:{role.value}"
    sig = hmac.new(secret_key.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{payload}:{sig}"


def verify_session_token(token: str, secret_key: str) -> tuple[str, UserRole] | None:
    """Verify a signed session token and return `(username, role)` or None."""
    parts = token.split(":")
    if len(parts) != 3:
        return None
    username, role_str, sig = parts
    try:
        role = UserRole(role_str)
    except ValueError:
        return None
    expected = sign_session_token(username, role, secret_key).split(":")[2]
    if not hmac.compare_digest(sig, expected):
        return None
    return username, role


def has_required_role(actual: UserRole, required: UserRole) -> bool:
    """Return True if `actual` meets or exceeds `required` privilege level."""
    return ROLE_RANK[actual] >= ROLE_RANK[required]
