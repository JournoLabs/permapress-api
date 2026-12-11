"""Short-lived sample media blobs for feed map Preview file (0113)."""

from __future__ import annotations

import secrets
from typing import Any

from django.core.cache import cache

CACHE_PREFIX = "feed-resolve-media:"
TTL_SECONDS = 600


def store_media_blob(
    *,
    content_type: str,
    data: bytes,
) -> str:
    token = secrets.token_urlsafe(24)
    cache.set(
        f"{CACHE_PREFIX}{token}",
        {"contentType": content_type, "data": data},
        TTL_SECONDS,
    )
    return token


def load_media_blob(token: str) -> dict[str, Any] | None:
    raw = cache.get(f"{CACHE_PREFIX}{token}")
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    content_type = raw.get("contentType")
    if not isinstance(data, (bytes, bytearray)) or not isinstance(content_type, str):
        return None
    return {"contentType": content_type, "data": bytes(data)}
