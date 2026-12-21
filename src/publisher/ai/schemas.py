"""Strict, fact-locked Pydantic schemas for AI-generated news SEO metadata."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator

from publisher.security.sanitizer import strip_urls


class SEOOutput(BaseModel):
    """Structured metadata returned by Gemini/OpenAI or deterministic fallback."""

    title: str = Field(min_length=5, max_length=100)
    description: str = Field(min_length=10, max_length=4000)
    tags: list[str] = Field(default_factory=list, max_length=25)
    hashtags: list[str] = Field(default_factory=list, max_length=15)
    playlist_key: str = Field(default="general_news", max_length=64)
    facebook_caption: str = Field(min_length=5, max_length=2000)
    short_caption: str = Field(min_length=5, max_length=280)

    @field_validator("title", "description", "facebook_caption", "short_caption")
    @classmethod
    def remove_unexpected_urls(cls, value: str) -> str:
        return strip_urls(value).strip()

    @field_validator("hashtags")
    @classmethod
    def normalize_hashtags(cls, values: list[str]) -> list[str]:
        normalized: list[str] = []
        seen: set[str] = set()
        for raw in values:
            tag = raw.strip().replace(" ", "")
            if not tag:
                continue
            if not tag.startswith("#"):
                tag = f"#{tag}"
            key = tag.lower()
            if key not in seen:
                seen.add(key)
                normalized.append(tag[:40])
        return normalized

    @field_validator("tags")
    @classmethod
    def normalize_tags(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        seen: set[str] = set()
        for raw in values:
            tag = raw.strip()[:50]
            if not tag:
                continue
            key = tag.lower()
            if key not in seen:
                seen.add(key)
                cleaned.append(tag)
        return cleaned
