"""Portfolio resolve (permapress 0197, 0210): ok, unreadable, gone, files, sites."""

from __future__ import annotations

import base64
import json
from typing import Any
from unittest import mock

import httpx
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.media_cache import load_media_blob
from permapress_api.auto_publish.portfolio_resolve import site_title

WALLET = "0x0000000000000000000000000000000000000002"
URL = "/api/portfolio/resolve"
MODULE = "permapress_api.auto_publish.portfolio_resolve"

PAGE_HTML = "<p>The council voted on Tuesday.</p>"
JPEG = b"\xff\xd8\xff\xe0" + b"j" * 60
MP3 = b"ID3" + b"m" * 90
PDF = b"%PDF-1.7\n" + b"p" * 120


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture(autouse=True)
def signed_in():
    """A wallet without a subscription: the portfolio resolve has no premium gate."""
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        yield


def _post(api_client: APIClient, body: dict[str, Any]):
    return api_client.post(URL, body, format="json", HTTP_AUTHORIZATION="Bearer t")


def _classified(cls: str, content_type: str = "", **extra: Any) -> dict[str, Any]:
    return {"class": cls, "contentType": content_type, "finalUrl": "", **extra}


def _file(data: bytes, content_type: str) -> dict[str, Any]:
    return {
        "base64": base64.b64encode(data).decode(),
        "contentType": content_type,
        "byteLength": len(data),
    }


def _upstream_error(upstream_status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://feed-ingest:1986/extract")
    response = httpx.Response(
        502,
        json={
            "error": f"Upstream fetch failed ({upstream_status})",
            "upstreamStatus": upstream_status,
        },
        request=request,
    )
    return httpx.HTTPStatusError("502", request=request, response=response)


def _blob(proxy_url: str) -> dict[str, Any] | None:
    return load_media_blob(proxy_url.rsplit("/", 1)[-1])


def test_requires_sign_in(api_client: APIClient) -> None:
    res = api_client.post(URL, {"url": "https://example.com/a"}, format="json")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("bad", [None, "", "not a link", "ftp://example.com/x"])
def test_refuses_what_is_not_a_link(api_client: APIClient, bad: str | None) -> None:
    res = _post(api_client, {"url": bad})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_article_ok_without_premium(api_client: APIClient) -> None:
    extracted = {
        "html": PAGE_HTML,
        "title": "Council votes",
        "siteName": "The Tidewater Ledger",
        "datePublished": "2025-06-03T08:00:00Z",
        "featureImageUrl": "https://cdn.example.com/hero.jpg",
    }
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", return_value=extracted) as extract,
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(JPEG, "image/jpeg"),
        ) as fetch,
    ):
        res = _post(api_client, {"url": "https://www.ledger.example/2025/06/council"})
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["state"] == "ok"
    assert body["kind"] == "page"
    assert body["title"] == "Council votes"
    assert body["outlet"] == "The Tidewater Ledger"
    assert body["datePublished"] == "2025-06-03T08:00:00Z"
    assert body["html"] == PAGE_HTML
    extract.assert_called_once_with(
        "https://www.ledger.example/2025/06/council",
        allow_empty=True,
    )
    fetch.assert_called_once_with(
        "https://cdn.example.com/hero.jpg",
        max_bytes=None,
    )
    blob = _blob(body["imageUrl"])
    assert blob == {"contentType": "image/jpeg", "data": JPEG}


def test_outlet_falls_back_to_the_domain(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", return_value={"html": PAGE_HTML}),
        mock.patch(f"{MODULE}.fetch_remote_file") as fetch,
    ):
        body = _post(api_client, {"url": "https://www.ledger.example/a"}).json()
    assert body["outlet"] == "ledger.example"
    assert "imageUrl" not in body
    assert "datePublished" not in body
    fetch.assert_not_called()


def test_page_with_no_body_is_unreadable_but_keeps_its_facts(
    api_client: APIClient,
) -> None:
    """A paywall's shell: the body can't be read; its title and date still stand."""
    extracted = {"html": "", "title": "Behind the wall", "datePublished": "2025-01-02"}
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", return_value=extracted),
    ):
        body = _post(api_client, {"url": "https://paper.example/walled"}).json()
    assert body["state"] == "unreadable"
    assert body["title"] == "Behind the wall"
    assert body["datePublished"] == "2025-01-02"
    assert "html" not in body


def test_blocked_probe_is_unreadable(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified(
                "unknown",
                status=403,
                error="Upstream probe failed (403)",
            ),
        ),
        mock.patch(f"{MODULE}.extract_article", side_effect=_upstream_error(403)),
    ):
        body = _post(api_client, {"url": "https://paper.example/blocked"}).json()
    assert body == {"state": "unreadable", "kind": "page", "outlet": "paper.example"}


def test_head_refused_but_get_serves_the_page(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified(
                "unknown",
                status=403,
                error="Upstream probe failed (403)",
            ),
        ),
        mock.patch(
            f"{MODULE}.extract_article",
            return_value={"html": PAGE_HTML, "title": "T"},
        ),
    ):
        body = _post(api_client, {"url": "https://paper.example/no-head"}).json()
    assert body["state"] == "ok"
    assert body["html"] == PAGE_HTML


@pytest.mark.parametrize("gone_status", [404, 410])
def test_probe_404_or_410_is_gone(api_client: APIClient, gone_status: int) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified(
                "unknown",
                status=gone_status,
                error="Upstream probe failed",
            ),
        ),
        mock.patch(f"{MODULE}.extract_article") as extract,
    ):
        body = _post(api_client, {"url": "https://paper.example/old"}).json()
    assert body == {"state": "gone", "kind": "page", "outlet": "paper.example"}
    extract.assert_not_called()


def test_extract_410_is_gone(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", side_effect=_upstream_error(410)),
    ):
        body = _post(api_client, {"url": "https://paper.example/removed"}).json()
    assert body["state"] == "gone"


def test_sidecar_down_is_unreadable(api_client: APIClient) -> None:
    with mock.patch(
        f"{MODULE}.classify_url",
        side_effect=httpx.ConnectError("refused"),
    ):
        body = _post(api_client, {"url": "https://paper.example/a"}).json()
    assert body["state"] == "unreadable"


@pytest.mark.parametrize(
    ("cls", "content_type", "data", "kind", "path"),
    [
        ("image", "image/jpeg", JPEG, "image", "/photo.jpg"),
        ("audio", "audio/mpeg", MP3, "audio", "/episode.mp3"),
        ("unknown", "application/pdf", PDF, "document", "/print.pdf"),
    ],
)
def test_files_are_kept_behind_the_media_proxy(  # noqa: PLR0913, PLR0917
    api_client: APIClient,
    cls: str,
    content_type: str,
    data: bytes,
    kind: str,
    path: str,
) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified(cls, content_type),
        ),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(data, content_type),
        ),
        mock.patch(f"{MODULE}.extract_article") as extract,
    ):
        body = _post(api_client, {"url": f"https://files.example{path}"}).json()
    assert body["state"] == "ok"
    assert body["kind"] == kind
    assert body["contentType"] == content_type
    assert body["fileBytes"] == len(data)
    assert body["outlet"] == "files.example"
    assert _blob(body["fileUrl"]) == {"contentType": content_type, "data": data}
    extract.assert_not_called()


@pytest.mark.parametrize("content_type", ["image/svg+xml", "text/html"])
def test_a_file_of_another_type_is_unreadable(
    api_client: APIClient,
    content_type: str,
) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("image", content_type),
        ),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(b"<svg/>", content_type),
        ),
    ):
        body = _post(api_client, {"url": "https://files.example/logo"}).json()
    assert body == {"state": "unreadable", "kind": "image", "outlet": "files.example"}


def test_a_page_whose_image_is_an_svg_has_no_image(api_client: APIClient) -> None:
    extracted = {
        "html": PAGE_HTML,
        "datePublished": "2025-06-03",
        "featureImageUrl": "https://cdn.example.com/hero.svg",
    }
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", return_value=extracted),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(b"<svg/>", "image/svg+xml"),
        ),
    ):
        body = _post(api_client, {"url": "https://www.ledger.example/a"}).json()
    assert body["state"] == "ok"
    assert body["html"] == PAGE_HTML
    assert "imageUrl" not in body


def test_pdf_by_extension_when_the_server_says_octet_stream(
    api_client: APIClient,
) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("unknown", "application/octet-stream"),
        ),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(PDF, "application/pdf"),
        ),
    ):
        body = _post(
            api_client,
            {"url": "https://files.example/Print%20Edition.PDF"},
        ).json()
    assert body["kind"] == "document"
    assert body["state"] == "ok"


def test_a_file_over_the_cap_is_reported_not_kept(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("audio", "audio/mpeg"),
        ),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value={"contentType": "audio/mpeg", "byteLength": len(MP3)},
        ) as fetch,
    ):
        body = _post(
            api_client,
            {"url": "https://files.example/long.mp3", "maxFileBytes": 10},
        ).json()
    fetch.assert_called_once_with("https://files.example/long.mp3", max_bytes=10)
    assert body["state"] == "ok"
    assert body["fileBytes"] == len(MP3)
    assert "fileUrl" not in body


def test_a_file_that_is_gone(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("image", "image/png"),
        ),
        mock.patch(f"{MODULE}.fetch_remote_file", side_effect=_upstream_error(404)),
    ):
        body = _post(api_client, {"url": "https://files.example/gone.png"}).json()
    assert body == {"state": "gone", "kind": "image", "outlet": "files.example"}


def test_video_file_is_a_link_only(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("video", "video/mp4"),
        ),
        mock.patch(f"{MODULE}.fetch_remote_file") as fetch,
    ):
        body = _post(api_client, {"url": "https://files.example/clip.mp4"}).json()
    assert body["state"] == "ok"
    assert body["kind"] == "video"
    assert "fileUrl" not in body
    fetch.assert_not_called()


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://www.youtube.com/watch?v=abc", "video"),
        ("https://youtu.be/abc", "video"),
        ("https://vimeo.com/123", "video"),
        ("https://open.spotify.com/episode/xyz", "audio"),
        ("https://podcasts.apple.com/us/podcast/x/id1", "audio"),
    ],
)
def test_player_pages_are_links_with_their_facts(
    api_client: APIClient,
    url: str,
    kind: str,
) -> None:
    extracted = {
        "html": "",
        "title": "Episode 12",
        "siteName": "YouTube",
        "featureImageUrl": "https://i.example/poster.jpg",
    }
    with (
        mock.patch(f"{MODULE}.classify_url") as classify,
        mock.patch(f"{MODULE}.extract_article", return_value=extracted),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(JPEG, "image/jpeg"),
        ),
    ):
        body = _post(api_client, {"url": url}).json()
    assert body["state"] == "ok"
    assert body["kind"] == kind
    assert body["title"] == "Episode 12"
    assert "html" not in body
    assert body["imageUrl"].startswith("/api/auto-publish/resolve-media/")
    classify.assert_not_called()


def test_og_image_that_is_not_an_image_is_dropped(api_client: APIClient) -> None:
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(
            f"{MODULE}.extract_article",
            return_value={
                "html": PAGE_HTML,
                "featureImageUrl": "https://cdn.example.com/x",
            },
        ),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            return_value=_file(b"<html>", "text/html"),
        ),
    ):
        body = _post(api_client, {"url": "https://paper.example/a"}).json()
    assert body["state"] == "ok"
    assert "imageUrl" not in body


# ---------------------------------------------------------------- sites (0210)

# permapress.xyz's metadata as feed-ingest reports it, fetched 2026-10-17.
SITE_HOME = {
    "html": "<p>PermaPress writes a post you have already published.</p>",
    "finalUrl": "https://permapress.xyz/",
    "title": "PermaPress — Publishing tools for the new internet",
    "siteName": "PermaPress",
    "ogType": "website",
    "featureImageUrl": "https://permapress.xyz/og.png",
    "icons": [
        {"url": "https://permapress.xyz/apple-touch-icon.png", "sizes": "180x180"},
    ],
    "manifestUrl": "https://permapress.xyz/site.webmanifest",
}
PNG = b"\x89PNG\r\n\x1a\n" + b"i" * 40
APPLE_TOUCH_PX = 180
MANIFEST_PX = 512


def _manifest(icons: list[dict[str, Any]]) -> dict[str, Any]:
    return _file(json.dumps({"icons": icons}).encode(), "application/manifest+json")


def _resolve(api_client: APIClient, url: str, extracted: dict[str, Any], files: Any):
    with (
        mock.patch(
            f"{MODULE}.classify_url",
            return_value=_classified("html", "text/html"),
        ),
        mock.patch(f"{MODULE}.extract_article", return_value=extracted),
        mock.patch(
            f"{MODULE}.fetch_remote_file",
            side_effect=lambda url, **_: files(url),
        ) as fetch,
    ):
        body = _post(api_client, {"url": url}).json()
    return body, [c.args[0] for c in fetch.call_args_list]


def test_a_home_page_is_a_site_with_no_copy(api_client: APIClient) -> None:
    body, fetched = _resolve(
        api_client,
        "https://www.permapress.xyz/",
        SITE_HOME,
        lambda _url: _file(JPEG, "image/jpeg"),
    )
    assert body["state"] == "ok"
    assert body["kind"] == "site"
    assert body["title"] == "PermaPress", "the site's name alone"
    assert body["outlet"] == "permapress.xyz", "the host, not og:site_name"
    assert "datePublished" not in body
    assert "html" not in body, "a site saves no copy"
    assert "iconSize" not in body
    assert fetched == ["https://permapress.xyz/og.png"]
    assert _blob(body["imageUrl"]) == {"contentType": "image/jpeg", "data": JPEG}


def test_an_article_on_the_same_host_is_a_page(api_client: APIClient) -> None:
    extracted = {
        **SITE_HOME,
        "title": "Why we write to Arweave",
        "datePublished": "2026-09-30T09:00:00Z",
    }
    body, _ = _resolve(
        api_client,
        "https://permapress.xyz/",
        extracted,
        lambda _url: _file(JPEG, "image/jpeg"),
    )
    assert body["kind"] == "page", "a published date always means an article"
    assert body["outlet"] == "PermaPress"
    assert body["datePublished"] == "2026-09-30T09:00:00Z"
    assert body["html"] == SITE_HOME["html"]


def test_a_page_with_no_signals_is_a_page(api_client: APIClient) -> None:
    body, _ = _resolve(
        api_client,
        "https://ledger.example/about",
        {"html": PAGE_HTML, "title": "About — The Ledger", "siteName": "The Ledger"},
        lambda _url: _file(JPEG, "image/jpeg"),
    )
    assert body["kind"] == "page"
    assert body["title"] == "About — The Ledger"


@pytest.mark.parametrize(
    ("url", "extra"),
    [
        ("https://tool.example/app?ref=x", {"jsonLdTypes": ["WebApplication"]}),
        ("https://tool.example/pricing", {"jsonLdTypes": ["Organization", "Product"]}),
        ("https://tool.example/", {}),
        ("https://tool.example", {}),
        ("https://tool.example/docs", {"ogType": "product"}),
    ],
)
def test_site_signals(api_client: APIClient, url: str, extra: dict[str, Any]) -> None:
    body, _ = _resolve(api_client, url, {"html": PAGE_HTML, **extra}, [])
    assert body["kind"] == "site"


@pytest.mark.parametrize(
    ("url", "extra"),
    [
        ("https://tool.example/?page=2", {}),
        ("https://tool.example/docs", {"ogType": "article"}),
        ("https://tool.example/docs", {"jsonLdTypes": ["Article", "Organization"]}),
        ("https://tool.example/", {"datePublished": "2025-01-02"}),
    ],
)
def test_page_signals(api_client: APIClient, url: str, extra: dict[str, Any]) -> None:
    body, _ = _resolve(api_client, url, {"html": PAGE_HTML, **extra}, [])
    assert body["kind"] == "page"


ROOT = "https://acme.example/"


@pytest.mark.parametrize(
    ("title", "site_name", "url", "expected"),
    [
        (
            "PermaPress — Publishing tools for the new internet",
            "PermaPress",
            "https://permapress.xyz/",
            "PermaPress",
        ),
        ("Linear \u2013 Plan and build products", " linear ", ROOT, "Linear"),
        ("Acme | Home - Welcome", "Acme", ROOT, "Acme"),
        ("Acme - The best | tools", "Acme", ROOT, "Acme"),
        ("Home | Acme", "Acme", ROOT, "Home | Acme"),
        ("Acme Tools", "Acme", ROOT, "Acme Tools"),
        ("Acme — Tools", "", ROOT, "Acme — Tools"),
        ("Acme-Tools — For you", "Acme-Tools", ROOT, "Acme-Tools"),
        (
            "GitHub - torvalds/linux: Linux kernel source tree",
            "GitHub",
            "https://github.com/torvalds/linux",
            "GitHub - torvalds/linux: Linux kernel source tree",
        ),
        ("Acme — Pricing", "Acme", "https://acme.example/pricing", "Acme — Pricing"),
        ("Acme — Search", "Acme", "https://acme.example/?q=tools", "Acme — Search"),
    ],
)
def test_site_title(title: str, site_name: str, url: str, expected: str) -> None:
    assert site_title(title, site_name, url) == expected


def test_a_repo_page_keeps_its_own_name(api_client: APIClient) -> None:
    """GitHub's repo title leads with og:site_name; only a root page drops the rest."""
    body, _ = _resolve(
        api_client,
        "https://github.com/torvalds/linux",
        {
            "html": PAGE_HTML,
            "title": "GitHub - torvalds/linux: Linux kernel source tree",
            "siteName": "GitHub",
            "ogType": "object",
        },
        lambda _url: _file(JPEG, "image/jpeg"),
    )
    assert body["kind"] == "site"
    assert body["title"] == "GitHub - torvalds/linux: Linux kernel source tree"


def test_no_og_image_saves_the_largest_square_manifest_icon(
    api_client: APIClient,
) -> None:
    extracted = {**SITE_HOME, "featureImageUrl": None}
    manifest = _manifest(
        [
            {"src": "/icon-192.png", "sizes": "192x192"},
            {"src": "icons/icon-512.png", "sizes": "512x512"},
            {"src": "/wide.png", "sizes": "1024x512"},
            {"src": "/logo.svg", "sizes": "any"},
        ],
    )
    files = {
        "https://permapress.xyz/site.webmanifest": manifest,
        "https://permapress.xyz/icons/icon-512.png": _file(PNG, "image/png"),
    }
    body, fetched = _resolve(
        api_client,
        "https://permapress.xyz/",
        extracted,
        files.get,
    )
    assert body["kind"] == "site"
    assert body["iconSize"] == MANIFEST_PX
    assert fetched == list(files)
    assert _blob(body["imageUrl"]) == {"contentType": "image/png", "data": PNG}


def test_no_manifest_icon_falls_back_to_the_apple_touch_icon(
    api_client: APIClient,
) -> None:
    extracted = {**SITE_HOME, "featureImageUrl": None}
    files = {
        "https://permapress.xyz/site.webmanifest": _manifest(
            [{"src": "/favicon-48.png", "sizes": "48x48"}],
        ),
        "https://permapress.xyz/apple-touch-icon.png": _file(PNG, "image/png"),
    }
    body, fetched = _resolve(
        api_client,
        "https://permapress.xyz/",
        extracted,
        files.get,
    )
    assert body["iconSize"] == APPLE_TOUCH_PX
    assert fetched == list(files)


def test_small_or_unsized_icons_leave_the_initials(api_client: APIClient) -> None:
    extracted = {
        **SITE_HOME,
        "featureImageUrl": None,
        "manifestUrl": None,
        "icons": [
            {"url": "https://permapress.xyz/apple-touch-icon.png"},
            {"url": "https://permapress.xyz/tiny.png", "sizes": "32x32"},
        ],
    }
    body, fetched = _resolve(api_client, "https://permapress.xyz/", extracted, [])
    assert body["kind"] == "site"
    assert "imageUrl" not in body
    assert "iconSize" not in body
    assert fetched == []


def test_a_manifest_that_fails_still_tries_the_apple_touch_icon(
    api_client: APIClient,
) -> None:
    extracted = {**SITE_HOME, "featureImageUrl": None}

    def files(url: str) -> dict[str, Any]:
        if url.endswith(".webmanifest"):
            return _file(b"not json", "text/plain")
        return _file(PNG, "image/png")

    body, _ = _resolve(api_client, "https://permapress.xyz/", extracted, files)
    assert body["iconSize"] == APPLE_TOUCH_PX
