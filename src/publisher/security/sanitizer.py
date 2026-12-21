"""Text sanitization and prompt-injection guardrails for newsroom editor notes."""

from __future__ import annotations

import re

# Remove ASCII control characters except newline (\n) and tab (\t)
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# Collapse excessive whitespace
_MULTI_SPACE_RE = re.compile(r"[ \t]{3,}")
# Strip HTML/script tags if accidentally pasted
_HTML_TAG_RE = re.compile(r"<[^>]{1,200}>")
# Flag obvious prompt-injection attempts inside editor metadata
_PROMPT_INJECTION_PATTERNS = (
    re.compile(r"ignore\s+(all\s+)?previous\s+instructions", re.IGNORECASE),
    re.compile(r"disregard\s+(all\s+)?(prior|above|system)", re.IGNORECASE),
    re.compile(r"system\s*:\s*", re.IGNORECASE),
    re.compile(r"<\s*/?\s*system\s*>", re.IGNORECASE),
    re.compile(r"reveal\s+(the\s+)?(api\s*key|secret|token|password)", re.IGNORECASE),
)
_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)


def sanitize_editor_text(raw_text: str, *, max_chars: int = 4000) -> str:
    """Clean untrusted editor text before storing or sending to an AI model."""
    cleaned = _CONTROL_CHARS_RE.sub("", raw_text)
    cleaned = _HTML_TAG_RE.sub(" ", cleaned)
    cleaned = _MULTI_SPACE_RE.sub("  ", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned


def has_prompt_injection_signals(text: str) -> bool:
    """Return True if text contains suspicious prompt-injection phrases."""
    return any(pattern.search(text) for pattern in _PROMPT_INJECTION_PATTERNS)


def strip_urls(text: str) -> str:
    """Strip arbitrary URLs from AI-generated descriptions/captions."""
    return _URL_RE.sub("", text).strip()
