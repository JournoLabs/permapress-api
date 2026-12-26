"""Short-lived media blobs behind resolve-media (0113, 0197, 0266)."""

from __future__ import annotations

import secrets
from typing import Any
from typing import NamedTuple

from django.core.cache import cache

CACHE_PREFIX = "feed-resolve-media:"
TTL_SECONDS = 600

# The only types resolve-media serves: what the feed map previews and what a portfolio
# clip keeps. SVG isn't one. PDF and octet-stream are here for clips, which save the
# bytes; some hosts send audio and PDFs as octet-stream.
SERVED_MEDIA_TYPES = frozenset(
    {
        "image/apng",
        "image/avif",
        "image/bmp",
        "image/gif",
        "image/heic",
        "image/heif",
        "image/jpeg",
        "image/jpg",
        "image/png",
        "image/tiff",
        "image/vnd.microsoft.icon",
        "image/webp",
        "image/x-icon",
        "image/x-ms-bmp",
        "audio/aac",
        "audio/aiff",
        "audio/flac",
        "audio/m4a",
        "audio/mp3",
        "audio/mp4",
        "audio/mpeg",
        "audio/ogg",
        "audio/opus",
        "audio/wav",
        "audio/wave",
        "audio/webm",
        "audio/x-aac",
        "audio/x-aiff",
        "audio/x-flac",
        "audio/x-m4a",
        "audio/x-mp3",
        "audio/x-mpeg",
        "audio/x-wav",
        "video/mp4",
        "video/ogg",
        "video/quicktime",
        "video/webm",
        "video/x-m4v",
        "application/octet-stream",
        "application/pdf",
    },
)


class StoredMedia(NamedTuple):
    token: str
    content_type: str


def served_media_type(content_type: str) -> str | None:
    """The listed type ``content_type`` names, whatever its case and parameters."""
    media_type = content_type.split(";", maxsplit=1)[0].strip().lower()
    return media_type if media_type in SERVED_MEDIA_TYPES else None


def store_media_blob(*, content_type: str, data: bytes) -> StoredMedia | None:
    """Keep ``data`` for ten minutes, or None when its type isn't one we serve."""
    media_type = served_media_type(content_type)
    if media_type is None:
        return None
    token = secrets.token_urlsafe(24)
    cache.set(
        f"{CACHE_PREFIX}{token}",
        {"contentType": media_type, "data": data},
        TTL_SECONDS,
    )
    return StoredMedia(token, media_type)


def load_media_blob(token: str) -> dict[str, Any] | None:
    raw = cache.get(f"{CACHE_PREFIX}{token}")
    if not isinstance(raw, dict):
        return None
    data = raw.get("data")
    content_type = raw.get("contentType")
    if not isinstance(data, (bytes, bytearray)) or not isinstance(content_type, str):
        return None
    # Checked again: a blob outlives a deploy that changes the list.
    media_type = served_media_type(content_type)
    if media_type is None:
        return None
    return {"contentType": media_type, "data": bytes(data)}
