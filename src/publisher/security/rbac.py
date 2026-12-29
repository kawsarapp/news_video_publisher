"""Role-Based Access Control (RBAC) for Newsroom Dashboard (Editor / Chief / Admin)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from enum import StrEnum

DEFAULT_SESSION_TTL_SECONDS = 86400 * 7  # 7 days


class UserRole(StrEnum):
    EDITOR = "editor"  # Upload videos & view queue / SEO lab
    CHIEF = "chief"  # Edit SEO, view analytics/reports & approve sensitive news
    ADMIN = "admin"  # Full control: API keys, accounts, kill switch, takedown, 2FA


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


def sign_session_token(
    username: str,
    role: UserRole,
    secret_key: str,
    *,
    ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS,
) -> str:
    """Create a signed stateless session token (`b64json.hmac`) with expiration."""
    body = json.dumps(
        {"u": username, "r": role.value, "exp": int(time.time()) + max(60, ttl_seconds)},
        separators=(",", ":"),
    ).encode("utf-8")
    b64 = base64.urlsafe_b64encode(body).rstrip(b"=").decode("ascii")
    sig = hmac.new(secret_key.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"{b64}.{sig}"


def verify_session_token(token: str, secret_key: str) -> tuple[str, UserRole] | None:
    """Verify a signed session token + expiry and return `(username, role)` or None."""
    if not token or "." not in token:
        return None
    parts = token.split(".", 1)
    if len(parts) != 2:
        return None
    b64, sig = parts
    expected = hmac.new(secret_key.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return None
    try:
        pad = "=" * (-len(b64) % 4)
        payload = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
        if int(payload.get("exp", 0)) < int(time.time()):
            return None
        username = str(payload["u"])
        role = UserRole(str(payload["r"]))
        return username, role
    except (ValueError, KeyError, TypeError):
        return None


def has_required_role(actual: UserRole, required: UserRole) -> bool:
    """Return True if `actual` meets or exceeds `required` privilege level."""
    return ROLE_RANK[actual] >= ROLE_RANK[required]
