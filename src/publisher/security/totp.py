"""Pure-Python RFC 6238 TOTP (Google Authenticator / Authy) & Telegram OTP 2FA (#14).

Zero external dependencies — works identically on Windows 10/11, Linux, and macOS.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
import urllib.parse


def generate_totp_secret(num_bytes: int = 20) -> str:
    """Generate a Base32 RFC 3548 secret compatible with Google Authenticator / Authy."""
    raw = secrets.token_bytes(num_bytes)
    return base64.b32encode(raw).decode("ascii").rstrip("=")


def build_otpauth_uri(
    secret: str,
    *,
    account_name: str = "admin",
    issuer: str = "NewsVideoPublisher",
) -> str:
    """Build standard otpauth:// URI for authenticator apps."""
    label = urllib.parse.quote(f"{issuer}:{account_name}")
    params = urllib.parse.urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": "6", "period": "30"}
    )
    return f"otpauth://totp/{label}?{params}"


def compute_totp(
    secret: str,
    *,
    for_time: int | None = None,
    step_seconds: int = 30,
    digits: int = 6,
) -> str:
    """Compute a 6-digit RFC 6238 TOTP code for the given Base32 secret."""
    normalized = secret.strip().replace(" ", "").upper()
    pad_len = (-len(normalized)) % 8
    key = base64.b32decode(normalized + ("=" * pad_len), casefold=True)
    counter = int((for_time if for_time is not None else time.time()) // step_seconds)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**digits)
    return f"{code_int:0{digits}d}"


def verify_totp(
    secret: str,
    code: str,
    *,
    window: int = 1,
    for_time: int | None = None,
    step_seconds: int = 30,
) -> bool:
    """Verify a 6-digit TOTP code with ±1 time-step (30s) clock-skew tolerance."""
    cleaned = code.strip().replace(" ", "")
    if not cleaned.isdigit() or len(cleaned) != 6:
        return False
    base_ts = int(for_time if for_time is not None else time.time())
    for offset in range(-window, window + 1):
        expected = compute_totp(
            secret, for_time=base_ts + (offset * step_seconds), step_seconds=step_seconds
        )
        if hmac.compare_digest(expected, cleaned):
            return True
    return False


def generate_telegram_otp() -> str:
    """Generate a cryptographically secure 6-digit Telegram OTP."""
    return f"{secrets.randbelow(900000) + 100000}"


def hash_otp(code: str) -> str:
    return hashlib.sha256(code.strip().encode("utf-8")).hexdigest()


def verify_otp_hash(code: str, expected_hash: str) -> bool:
    return hmac.compare_digest(hash_otp(code), expected_hash)
