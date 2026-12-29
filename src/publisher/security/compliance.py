"""Newsroom Compliance Guard — flags sensitive/legal news for 2-step Chief approval."""

from __future__ import annotations

import re

DEFAULT_SENSITIVE_KEYWORDS = (
    # Legal / Court / Defamation risk (Bangla + English)
    "মামলা",
    "আদালত",
    "হাইকোর্ট",
    "সুপ্রিম কোর্ট",
    "গ্রেপ্তার",
    "ধর্ষণ",
    "হত্যা",
    "দুর্নীতি",
    "সংঘর্ষ",
    "court",
    "lawsuit",
    "defamation",
    "arrested",
    "murder",
    "rape",
    "verdict",
    "riot",
)


def find_sensitive_keywords(
    text: str,
    *,
    custom_keywords: tuple[str, ...] | list[str] | None = None,
) -> list[str]:
    """Return any sensitive newsroom keywords present in editor text or generated title."""
    keywords = custom_keywords if custom_keywords is not None else DEFAULT_SENSITIVE_KEYWORDS
    lowered = text.lower()
    matched: list[str] = []
    for kw in keywords:
        token = kw.strip().lower()
        if not token:
            continue
        if token.isascii():
            if re.search(rf"\b{re.escape(token)}\b", lowered):
                matched.append(kw)
        elif token in lowered:
            matched.append(kw)
    return matched
