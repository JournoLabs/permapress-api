"""resolve-media serves only known media types, whatever the remote host sent."""

from __future__ import annotations

import base64
from typing import Any
from unittest import mock

import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.media_cache import CACHE_PREFIX
from permapress_api.auto_publish.media_cache import store_media_blob

WALLET = "0x0000000000000000000000000000000000000002"
VIEWS = "permapress_api.auto_publish.views"
MEDIA_PATH = "/api/auto-publish/resolve-media/"
DATA = b"file bytes"

REFUSED = [
    "text/html",
    "TEXT/HTML",
    "text/html; charset=utf-8",
    "application/xhtml+xml",
    "text/xml",
    "application/xml",
    "application/rss+xml",
    "image/svg+xml",
    "Image/SVG+XML",
    "image/svg+xml; charset=utf-8",
    " image/svg+xml ",
    "image/svg",
    "image/unknown",
    "image/",
    "text/plain",
    "text/javascript",
    "multipart/x-mixed-replace",
    "image/png, text/html",
    "image/png text/html",
    "text/html, image/png",
    "*/*",
    ";image/png",
    "",
]

SERVED = [
    ("image/jpeg", "image/jpeg"),
    ("IMAGE/PNG", "image/png"),
    ("image/webp; q=1", "image/webp"),
    (" image/gif ", "image/gif"),
    ("image/png; x=text/html", "image/png"),
    ("image/avif", "image/avif"),
    ("audio/mpeg", "audio/mpeg"),
    ("audio/x-m4a", "audio/x-m4a"),
    ("video/mp4", "video/mp4"),
    ("application/pdf", "application/pdf"),
    ("application/octet-stream", "application/octet-stream"),
]


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.mark.parametrize("content_type", REFUSED)
def test_other_types_are_not_stored(content_type: str) -> None:
    assert store_media_blob(content_type=content_type, data=DATA) is None


@pytest.mark.parametrize("content_type", REFUSED)
def test_a_stored_blob_of_another_type_is_not_served(
    api_client: APIClient,
    content_type: str,
) -> None:
    """The type is checked when serving too: a blob can predate the list."""
    cache.set(f"{CACHE_PREFIX}old", {"contentType": content_type, "data": DATA}, 60)
    res = api_client.get(f"{MEDIA_PATH}old")
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert res.content == b""


@pytest.mark.parametrize(("content_type", "served"), SERVED)
def test_known_types_are_served_by_their_listed_name(
    api_client: APIClient,
    content_type: str,
    served: str,
) -> None:
    stored = store_media_blob(content_type=content_type, data=DATA)
    assert stored is not None
    assert stored.content_type == served
    res = api_client.get(f"{MEDIA_PATH}{stored.token}")
    assert res.status_code == status.HTTP_200_OK
    assert res["Content-Type"] == served
    assert res.content == DATA


def test_a_stored_blob_is_served_by_its_listed_name(api_client: APIClient) -> None:
    cache.set(
        f"{CACHE_PREFIX}old",
        {"contentType": "Image/PNG; charset=x", "data": DATA},
        60,
    )
    assert api_client.get(f"{MEDIA_PATH}old")["Content-Type"] == "image/png"


def test_response_headers(api_client: APIClient, settings: Any) -> None:
    settings.SECURE_CONTENT_TYPE_NOSNIFF = False
    stored = store_media_blob(content_type="image/png", data=DATA)
    assert stored is not None
    res = api_client.get(f"{MEDIA_PATH}{stored.token}")
    assert res["X-Content-Type-Options"] == "nosniff"
    assert res["Content-Security-Policy"] == "default-src 'none'; sandbox"
    assert res["Cache-Control"] == "private, max-age=60"


def _resolve(api_client: APIClient, media_class: str, content_type: str) -> dict:
    with (
        mock.patch(
            "permapress_api.billing.auth.verify_billing_jwt",
            return_value=WALLET,
        ),
        mock.patch(f"{VIEWS}._require_premium", return_value=None),
        mock.patch(
            f"{VIEWS}.classify_url",
            return_value={"class": media_class, "contentType": content_type},
        ),
        mock.patch(
            f"{VIEWS}.fetch_remote_file",
            return_value={
                "base64": base64.b64encode(DATA).decode(),
                "contentType": content_type,
                "byteLength": len(DATA),
            },
        ),
    ):
        res = api_client.post(
            "/api/auto-publish/resolve",
            {"url": "https://files.example/a"},
            format="json",
            HTTP_AUTHORIZATION="Bearer t",
        )
    assert res.status_code == status.HTTP_200_OK
    return res.json()


def test_feed_sample_without_a_preview_can_still_be_mapped(
    api_client: APIClient,
) -> None:
    """The app drops a file from the map's sources when the answer has an ``error``."""
    body = _resolve(api_client, "image", "image/svg+xml")
    assert body == {"class": "image", "contentType": "image/svg+xml"}


def test_feed_sample_names_the_type_it_is_served_as(api_client: APIClient) -> None:
    body = _resolve(api_client, "audio", "Audio/MPEG")
    assert body["contentType"] == "audio/mpeg"
    assert api_client.get(body["mediaProxyUrl"])["Content-Type"] == "audio/mpeg"
