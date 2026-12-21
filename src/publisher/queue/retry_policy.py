"""Dead-Letter Queue (DLQ) & Smart Exponential Backoff retry policy."""

from __future__ import annotations

from dataclasses import dataclass

import httpx

BACKOFF_SCHEDULE_SECONDS = (60, 300, 900)  # 1m -> 5m -> 15m
PERMANENT_HTTP_CODES = frozenset({400, 401, 403, 404, 422})


@dataclass(frozen=True, slots=True)
class RetryDecision:
    should_retry: bool
    delay_seconds: int
    reason: str
    send_to_dlq: bool


def classify_error_for_retry(exc: Exception, *, attempt: int) -> RetryDecision:
    """Distinguish transient network/rate errors from permanent auth/policy failures."""
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in PERMANENT_HTTP_CODES:
            return RetryDecision(
                should_retry=False,
                delay_seconds=0,
                reason=f"Permanent HTTP {code} error (check token/quota/policy)",
                send_to_dlq=True,
            )

    if attempt >= len(BACKOFF_SCHEDULE_SECONDS):
        return RetryDecision(
            should_retry=False,
            delay_seconds=0,
            reason=f"Max retries ({len(BACKOFF_SCHEDULE_SECONDS)}) exhausted",
            send_to_dlq=True,
        )

    delay = BACKOFF_SCHEDULE_SECONDS[attempt]
    return RetryDecision(
        should_retry=True,
        delay_seconds=delay,
        reason=f"Transient error — scheduling retry #{attempt + 1} in {delay}s",
        send_to_dlq=False,
    )
