"""Portfolio image candidates (permapress 0266): what a clip's page offers to pick."""

from __future__ import annotations

import base64
import io
import json
from typing import TYPE_CHECKING
from typing import Any
from unittest import mock

import httpx
import pytest
from PIL import Image
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.media_cache import load_media_blob

if TYPE_CHECKING:
    from collections.abc import Callable

WALLET = "0x0000000000000000000000000000000000000002"
URL = "/api/portfolio/images"
MODULE = "permapress_api.auto_publish.portfolio_images"
RESOLVE_MODULE = "permapress_api.auto_publish.portfolio_resolve"

PROFILE = "https://github.com/someone"
AVATAR = "https://avatars.githubusercontent.com/u/1?v=4&size=400"
FLUID_ICON = "https://github.com/fluidicon.png"
ICON_PX = 512
AVATAR_PX = 400


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture(autouse=True)
def signed_in():
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        yield


def _png(width: int, height: int, colour: tuple[int, int, int] = (20, 20, 20)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(out, format="PNG")
    return out.getvalue()


def _file(data: bytes, content_type: str = "image/png") -> dict[str, Any]:
    return {
        "base64": base64.b64encode(data).decode(),
        "contentType": content_type,
        "byteLength": len(data),
    }


def _upstream_error(upstream_status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("POST", "http://feed-ingest:1986/page-images")
    response = httpx.Response(
        502,
        json={"error": "Upstream fetch failed", "upstreamStatus": upstream_status},
        request=request,
    )
    return httpx.HTTPStatusError("502", request=request, response=response)


def _files(by_url: dict[str, dict[str, Any]]) -> Callable[..., dict[str, Any]]:
    """feed-ingest's answers: a file over ``max_bytes`` comes without its bytes."""

    def fetch(url: str, *, max_bytes: int | None = None) -> dict[str, Any]:
        if url not in by_url:
            raise _upstream_error(404)
        file = by_url[url]
        if max_bytes is not None and len(base64.b64decode(file["base64"])) > max_bytes:
            return {k: v for k, v in file.items() if k != "base64"}
        return file

    return fetch


def _candidates(
    api_client: APIClient,
    pages: dict[str, dict[str, Any]],
    files: dict[str, dict[str, Any]],
    url: str = PROFILE,
    **body: Any,
) -> tuple[dict[str, Any], list[str], list[str]]:
    """Post for ``url``; returns the body, the pages listed and the files fetched."""

    def listed(page_url: str) -> dict[str, Any]:
        if page_url not in pages:
            raise _upstream_error(404)
        return pages[page_url]

    fetch = mock.Mock(side_effect=_files(files))
    with (
        mock.patch(f"{MODULE}.page_images", side_effect=listed) as page_images,
        mock.patch(f"{MODULE}.fetch_remote_file", fetch),
        mock.patch(f"{RESOLVE_MODULE}.fetch_remote_file", fetch),
    ):
        res = api_client.post(
            URL,
            {"url": url, **body},
            format="json",
            HTTP_AUTHORIZATION="Bearer t",
        )
    assert res.status_code == status.HTTP_200_OK
    return (
        res.json(),
        [c.args[0] for c in page_images.call_args_list],
        sorted(c.args[0] for c in fetch.call_args_list),
    )


def _strip(body: dict[str, Any]) -> list[tuple[str, int, int]]:
    return [(c["source"], c["width"], c["height"]) for c in body["candidates"]]


# A GitHub profile as feed-ingest lists it: the avatar as og:image and twitter:image,
# GitHub's logo as fluid-icon, and badges and footer art in the body (0266's context).
GITHUB_PROFILE = {
    "finalUrl": PROFILE,
    "images": [
        {"url": AVATAR, "source": "og:image"},
        {"url": AVATAR, "source": "twitter:image"},
        {"url": FLUID_ICON, "source": "fluid-icon"},
        {"url": "https://avatars.githubusercontent.com/u/1?s=64&v=4", "source": "body"},
        {
            "url": "https://github.githubassets.com/badge-a.png",
            "source": "body",
            "width": 64,
            "height": 64,
        },
        {"url": "https://github.githubassets.com/footer.png", "source": "body"},
        {"url": "https://github.githubassets.com/pinned.png", "source": "body"},
    ],
}
GITHUB_FILES = {
    AVATAR: _file(_png(AVATAR_PX, AVATAR_PX, (200, 120, 90))),
    FLUID_ICON: _file(_png(ICON_PX, ICON_PX)),
    "https://github.githubassets.com/footer.png": _file(_png(320, 60)),
    "https://github.githubassets.com/pinned.png": _file(_png(640, 320, (1, 2, 3))),
}


def test_requires_sign_in(api_client: APIClient) -> None:
    res = api_client.post(URL, {"url": PROFILE}, format="json")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.parametrize("bad", [None, "", "ftp://example.com/x"])
def test_refuses_what_is_not_a_link(api_client: APIClient, bad: str | None) -> None:
    res = api_client.post(
        URL,
        {"url": bad},
        format="json",
        HTTP_AUTHORIZATION="Bearer t",
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_a_github_profile_offers_the_avatar_and_the_fluid_icon(
    api_client: APIClient,
) -> None:
    body, pages, fetched = _candidates(
        api_client,
        {PROFILE: GITHUB_PROFILE},
        GITHUB_FILES,
    )
    assert body["state"] == "ok"
    assert _strip(body) == [
        ("og:image", AVATAR_PX, AVATAR_PX),
        ("fluid-icon", ICON_PX, ICON_PX),
        ("body", 640, 320),
    ]
    assert [c["icon"] for c in body["candidates"]] == [False, True, False]
    # The badge (declared 64px) and the footer art (measured 60px) are the skipped two.
    assert body["skipped"] == 2  # noqa: PLR2004
    assert pages == [PROFILE]
    # The avatar is fetched once, whatever size its URLs ask for; the badge never is.
    assert AVATAR in fetched
    assert fetched.count(AVATAR) == 1
    assert "https://github.githubassets.com/badge-a.png" not in fetched
    logo = body["candidates"][1]["imageUrl"]
    assert logo.startswith("/api/auto-publish/resolve-media/")
    blob = load_media_blob(logo.rsplit("/", 1)[-1])
    assert blob is not None
    assert blob["data"] == base64.b64decode(GITHUB_FILES[FLUID_ICON]["base64"])


def test_previews_come_first_then_icons_then_the_body(api_client: APIClient) -> None:
    page: dict[str, Any] = {
        "images": [
            {"url": "https://example.com/body.png", "source": "body"},
            {"url": "https://example.com/apple.png", "source": "apple-touch-icon"},
            {"url": "https://example.com/ld.png", "source": "json-ld"},
            {"url": "https://example.com/tw.png", "source": "twitter:image"},
            {"url": "https://example.com/og.png", "source": "og:image"},
        ],
    }
    files = {
        "https://example.com/body.png": _file(_png(300, 300, (1, 1, 1))),
        "https://example.com/apple.png": _file(_png(180, 180, (2, 2, 2))),
        "https://example.com/ld.png": _file(_png(800, 800, (3, 3, 3))),
        "https://example.com/tw.png": _file(_png(1200, 600, (4, 4, 4))),
        "https://example.com/og.png": _file(_png(1200, 630, (5, 5, 5))),
    }
    body, _, _ = _candidates(api_client, {PROFILE: page}, files)
    assert [c["source"] for c in body["candidates"]] == [
        "og:image",
        "twitter:image",
        "json-ld",
        "apple-touch-icon",
        "body",
    ]


def test_icons_are_the_largest_square_of_each_and_64px_or_more(
    api_client: APIClient,
) -> None:
    page: dict[str, Any] = {
        "manifestUrl": "https://example.com/site.webmanifest",
        "images": [
            {
                "url": "https://example.com/apple-57.png",
                "source": "apple-touch-icon",
                "sizes": "57x57",
            },
            {
                "url": "https://example.com/apple-180.png",
                "source": "apple-touch-icon",
                "sizes": "180x180",
            },
            {"url": "https://example.com/fluid.png", "source": "fluid-icon"},
        ],
    }
    manifest = {
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192"},
            {"src": "/icon-512.png", "sizes": "512x512"},
            {"src": "/unsized.png"},
        ],
    }
    files = {
        "https://example.com/site.webmanifest": _file(
            json.dumps(manifest).encode(),
            "application/manifest+json",
        ),
        "https://example.com/icon-512.png": _file(_png(512, 512, (9, 9, 9))),
        "https://example.com/apple-180.png": _file(_png(180, 180, (8, 8, 8))),
        # A fluid-icon that turns out to be 48px is skipped.
        "https://example.com/fluid.png": _file(_png(48, 48, (7, 7, 7))),
    }
    body, _, fetched = _candidates(api_client, {PROFILE: page}, files)
    assert _strip(body) == [("manifest", 512, 512), ("apple-touch-icon", 180, 180)]
    assert body["skipped"] == 1
    assert "https://example.com/icon-192.png" not in fetched
    assert "https://example.com/apple-57.png" not in fetched


def test_a_wide_icon_is_not_offered(api_client: APIClient) -> None:
    page: dict[str, Any] = {
        "images": [{"url": "https://example.com/fluid.png", "source": "fluid-icon"}],
    }
    files = {"https://example.com/fluid.png": _file(_png(300, 100))}
    pages = {PROFILE: page, "https://github.com/": {"images": []}}
    body, _, _ = _candidates(api_client, pages, files)
    assert body["candidates"] == []


def test_an_svg_is_not_offered(api_client: APIClient) -> None:
    svg = "https://site.example/hero.svg"
    png = "https://site.example/hero.png"
    page = {
        "finalUrl": PROFILE,
        "images": [
            {"url": svg, "source": "og:image", "width": 1200, "height": 630},
            {"url": png, "source": "twitter:image"},
        ],
    }
    files = {
        svg: _file(b"<svg/>", "image/svg+xml"),
        png: _file(_png(1200, 630)),
    }
    body, _, _ = _candidates(api_client, {PROFILE: page}, files)
    assert _strip(body) == [("twitter:image", 1200, 630)]


def test_at_most_eight_candidates(api_client: APIClient) -> None:
    page: dict[str, Any] = {
        "images": [
            {"url": f"https://example.com/{i}.png", "source": "body"} for i in range(12)
        ],
    }
    files = {
        f"https://example.com/{i}.png": _file(_png(300, 300, (i, i, i)))
        for i in range(12)
    }
    body, _, _ = _candidates(api_client, {PROFILE: page}, files)
    assert len(body["candidates"]) == 8  # noqa: PLR2004


def test_the_same_bytes_count_once(api_client: APIClient) -> None:
    same = _file(_png(600, 400))
    page: dict[str, Any] = {
        "images": [
            {"url": "https://example.com/og.png", "source": "og:image"},
            {"url": "https://cdn.example.com/og-copy.png", "source": "twitter:image"},
        ],
    }
    files = {
        "https://example.com/og.png": same,
        "https://cdn.example.com/og-copy.png": same,
    }
    body, _, _ = _candidates(api_client, {PROFILE: page}, files)
    assert _strip(body) == [("og:image", 600, 400)]


def test_an_image_over_max_file_bytes_is_not_offered(api_client: APIClient) -> None:
    page: dict[str, Any] = {
        "images": [{"url": "https://example.com/og.png", "source": "og:image"}],
    }
    files = {"https://example.com/og.png": _file(_png(600, 400))}
    pages = {PROFILE: page, "https://github.com/": {"images": []}}
    body, _, _ = _candidates(api_client, pages, files, maxFileBytes=10)
    assert body["candidates"] == []


def test_the_home_page_is_searched_only_when_the_page_offers_nothing(
    api_client: APIClient,
) -> None:
    empty: dict[str, Any] = {"finalUrl": "https://news.example/story", "images": []}
    home: dict[str, Any] = {
        "finalUrl": "https://news.example/",
        "images": [{"url": "https://news.example/logo.png", "source": "fluid-icon"}],
    }
    files = {"https://news.example/logo.png": _file(_png(256, 256))}
    body, pages, _ = _candidates(
        api_client,
        {"https://news.example/story": empty, "https://news.example/": home},
        files,
        url="https://news.example/story",
    )
    assert pages == ["https://news.example/story", "https://news.example/"]
    assert _strip(body) == [("home-page", 256, 256)]
    assert body["candidates"][0]["icon"] is True


def test_the_home_page_is_not_searched_when_the_page_has_an_image(
    api_client: APIClient,
) -> None:
    _, pages, _ = _candidates(api_client, {PROFILE: GITHUB_PROFILE}, GITHUB_FILES)
    assert pages == [PROFILE]


def test_a_home_page_is_not_searched_twice(api_client: APIClient) -> None:
    body, pages, _ = _candidates(
        api_client,
        {"https://example.com/": {"finalUrl": "https://example.com/", "images": []}},
        {},
        url="https://example.com/",
    )
    assert pages == ["https://example.com/"]
    assert body == {"state": "ok", "candidates": [], "skipped": 0}


# seedprotocol.io as feed-ingest lists it: a single-page-app shell whose manifest names
# only an SVG, with an unlinked PNG at the default touch icon path (0267's context).
SPA = "https://www.spa.example/"
SPA_ICON = "https://www.spa.example/apple-touch-icon.png"
SPA_SHELL: dict[str, Any] = {"finalUrl": SPA, "images": []}


def test_a_page_with_nothing_offers_the_default_touch_icon(
    api_client: APIClient,
) -> None:
    body, pages, fetched = _candidates(
        api_client,
        {SPA: SPA_SHELL},
        {SPA_ICON: _file(_png(180, 180))},
        url=SPA,
    )
    assert pages == [SPA]
    assert fetched == [SPA_ICON]
    assert _strip(body) == [("apple-touch-icon", 180, 180)]
    assert body["candidates"][0]["icon"] is True


def test_a_deeper_page_offers_it_as_from_the_home_page(api_client: APIClient) -> None:
    story, home = "https://news.example/story", "https://news.example/"
    body, pages, _ = _candidates(
        api_client,
        {
            story: {"finalUrl": story, "images": []},
            home: {"finalUrl": home, "images": []},
        },
        {"https://news.example/apple-touch-icon.png": _file(_png(180, 180))},
        url=story,
    )
    assert pages == [story, home]
    assert _strip(body) == [("home-page", 180, 180)]


def test_the_default_touch_icon_follows_the_icon_rules(api_client: APIClient) -> None:
    for data, content_type in (
        (_png(57, 57), "image/png"),
        (_png(180, 120), "image/png"),
        (b"<!doctype html><div id=root></div>", "text/html"),
    ):
        body, _, _ = _candidates(
            api_client,
            {SPA: SPA_SHELL},
            {SPA_ICON: _file(data, content_type)},
            url=SPA,
        )
        assert body["candidates"] == []


def test_the_default_touch_icon_is_not_fetched_when_the_page_has_an_image(
    api_client: APIClient,
) -> None:
    _, _, fetched = _candidates(api_client, {PROFILE: GITHUB_PROFILE}, GITHUB_FILES)
    assert "https://github.com/apple-touch-icon.png" not in fetched


def test_a_named_touch_icon_is_not_fetched_again(api_client: APIClient) -> None:
    page = {
        "finalUrl": SPA,
        "images": [{"url": SPA_ICON, "source": "apple-touch-icon"}],
    }
    body, _, fetched = _candidates(
        api_client,
        {SPA: page},
        {SPA_ICON: _file(_png(57, 57))},
        url=SPA,
    )
    assert fetched == [SPA_ICON]
    assert body == {"state": "ok", "candidates": [], "skipped": 1}


@pytest.mark.parametrize(("upstream", "state"), [(404, "gone"), (403, "unreadable")])
def test_a_page_that_cannot_be_read(
    api_client: APIClient,
    upstream: int,
    state: str,
) -> None:
    with mock.patch(f"{MODULE}.page_images", side_effect=_upstream_error(upstream)):
        res = api_client.post(
            URL,
            {"url": PROFILE},
            format="json",
            HTTP_AUTHORIZATION="Bearer t",
        )
    assert res.json() == {"state": state, "candidates": [], "skipped": 0}
