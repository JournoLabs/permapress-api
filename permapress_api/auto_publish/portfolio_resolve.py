"""Resolve a link for a portfolio clip (permapress 0197, 0199, 0210).

The same feed-ingest path as the feed map's resolve (0113): ``classify_url``, then
``extract_article`` for a page or ``fetch_remote_file`` for a file. Nothing here is
stored: the page's html and the fetched bytes go back to the SPA, which keeps them with
the clip until the author publishes.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from typing import Any
from urllib.parse import urljoin
from urllib.parse import urlparse

import httpx

from permapress_api.auto_publish.ingest_client import classify_url
from permapress_api.auto_publish.ingest_client import extract_article
from permapress_api.auto_publish.ingest_client import fetch_remote_file
from permapress_api.auto_publish.media_cache import store_media_blob

logger = logging.getLogger(__name__)

STATE_OK = "ok"
STATE_UNREADABLE = "unreadable"
STATE_GONE = "gone"

GONE_STATUSES = frozenset({404, 410})

# Player pages are links only (0199); their kind comes from the host (0198).
PLAYER_KINDS: dict[str, str] = {
    "youtube.com": "video",
    "m.youtube.com": "video",
    "youtu.be": "video",
    "vimeo.com": "video",
    "player.vimeo.com": "video",
    "open.spotify.com": "audio",
    "podcasts.apple.com": "audio",
}

MEDIA_PROXY_PATH = "/api/auto-publish/resolve-media/"

# JSON-LD types that name a page to visit rather than read (0210).
SITE_SCHEMA_TYPES = frozenset(
    {
        "WebSite",
        "WebApplication",
        "SoftwareApplication",
        "MobileApplication",
        "Product",
    },
)
# The separators a site's title rule splits on (0210), first occurrence wins: em dash,
# en dash, bar, hyphen.
TITLE_SEPARATORS = (" \u2014 ", " \u2013 ", " | ", " - ")
# A smaller icon isn't used; the slot falls back to initials (0210, 0002).
ICON_MIN_PX = 64
SQUARE_SIZE = re.compile(r"^(\d+)x(\d+)$", re.IGNORECASE)


def _host(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    return host.removeprefix("www.")


def _is_pdf(content_type: str, url: str) -> bool:
    if content_type.split(";", maxsplit=1)[0].strip().lower() == "application/pdf":
        return True
    return urlparse(url).path.lower().endswith(".pdf")


def _upstream_status(exc: Exception) -> int | None:
    """The origin's status that feed-ingest reports on a failed extract or fetch."""
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    try:
        body = exc.response.json()
    except ValueError:
        return None
    value = body.get("upstreamStatus") if isinstance(body, dict) else None
    return value if isinstance(value, int) else None


def _store_fetched(
    url: str,
    *,
    max_bytes: int | None,
    want: str | None = None,
) -> dict[str, Any] | None:
    """Fetch a file and keep it behind the media proxy for ten minutes.

    Returns ``contentType``, ``fileBytes`` and ``fileUrl`` (absent when the file is over
    ``max_bytes``), or None when it couldn't be fetched, isn't of the ``want`` type or
    is of a type resolve-media doesn't serve.
    """
    fetched = fetch_remote_file(url, max_bytes=max_bytes)
    b64 = fetched.get("base64")
    content_type = fetched.get("contentType")
    if not isinstance(content_type, str):
        return None
    if want and not content_type.lower().startswith(want):
        return None
    if not isinstance(b64, str):
        return {"contentType": content_type, "fileBytes": fetched["byteLength"]}
    raw = base64.b64decode(b64)
    stored = store_media_blob(content_type=content_type, data=raw)
    if stored is None:
        return None
    return {
        "contentType": stored.content_type,
        "fileBytes": len(raw),
        "fileUrl": f"{MEDIA_PROXY_PATH}{stored.token}",
    }


def _text(extracted: dict[str, Any], key: str) -> str:
    value = extracted.get(key)
    return value.strip() if isinstance(value, str) else ""


def _is_host_root(url: str) -> bool:
    parsed = urlparse(url)
    return parsed.path in {"", "/"} and not parsed.query


def is_site(extracted: dict[str, Any], url: str) -> bool:
    """A page to visit, not read (0210).

    No published date, and a non-article ``og:type``, a site-like JSON-LD type, or a
    host's root URL. A published date always means an article.
    """
    if _text(extracted, "datePublished"):
        return False
    og_type = _text(extracted, "ogType").lower()
    if og_type and og_type != "article":
        return True
    types = extracted.get("jsonLdTypes")
    if isinstance(types, list) and SITE_SCHEMA_TYPES.intersection(
        t for t in types if isinstance(t, str)
    ):
        return True
    return _is_host_root(url)


def site_title(title: str, site_name: str, url: str) -> str:
    """The site's name alone when a host's root page's title leads with it (0210).

    *PermaPress — Publishing tools for the new internet* at ``https://permapress.xyz/``
    with ``og:site_name`` *PermaPress* is *PermaPress*. Any other page keeps its title:
    on *GitHub - torvalds/linux: Linux kernel source tree* the site name leads, but the
    page's own name follows it.
    """
    name = site_name.strip().casefold()
    if not name or not _is_host_root(url):
        return title
    cuts = [i for sep in TITLE_SEPARATORS if (i := title.find(sep)) > 0]
    if not cuts:
        return title
    head = title[: min(cuts)].strip()
    return head if head.casefold() == name else title


def _page_facts(extracted: dict[str, Any], url: str) -> dict[str, Any]:
    out: dict[str, Any] = {}
    title = extracted.get("title")
    if isinstance(title, str) and title.strip():
        out["title"] = title.strip()
    site = extracted.get("siteName")
    out["outlet"] = (
        site.strip() if isinstance(site, str) and site.strip() else _host(url)
    )
    date = extracted.get("datePublished")
    if isinstance(date, str) and date.strip():
        out["datePublished"] = date.strip()
    return out


def _page_image(extracted: dict[str, Any], *, max_bytes: int | None) -> str | None:
    """The page's og:image, held behind the media proxy (the image is ours, 0198)."""
    image_url = extracted.get("featureImageUrl")
    if not isinstance(image_url, str) or not image_url:
        return None
    try:
        stored = _store_fetched(image_url, max_bytes=max_bytes, want="image/")
    except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
        logger.info("portfolio resolve image fetch failed for %s: %s", image_url, exc)
        return None
    return stored.get("fileUrl") if stored else None


def _square_edge(sizes: Any) -> int | None:
    """The largest square edge in a ``sizes`` value (``"192x192 512x512"``)."""
    if not isinstance(sizes, str):
        return None
    edges = [
        int(m.group(1))
        for token in sizes.split()
        if (m := SQUARE_SIZE.match(token)) and m.group(1) == m.group(2)
    ]
    return max(edges, default=None)


def _largest_icon(icons: list[tuple[str, Any]]) -> tuple[str, int] | None:
    """The largest square icon of at least ``ICON_MIN_PX``, by its declared size.

    An icon with no declared size isn't used: nothing here measures it.
    """
    best: tuple[str, int] | None = None
    for url, sizes in icons:
        edge = _square_edge(sizes)
        if edge and edge >= ICON_MIN_PX and (best is None or edge > best[1]):
            best = (url, edge)
    return best


def _manifest_icons(manifest_url: str) -> list[tuple[str, Any]]:
    try:
        fetched = fetch_remote_file(manifest_url)
        raw = base64.b64decode(fetched.get("base64") or "")
        manifest = json.loads(raw)
    except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
        logger.info("portfolio resolve manifest failed for %s: %s", manifest_url, exc)
        return []
    icons = manifest.get("icons") if isinstance(manifest, dict) else None
    if not isinstance(icons, list):
        return []
    return [
        (urljoin(manifest_url, icon["src"]), icon.get("sizes"))
        for icon in icons
        if isinstance(icon, dict) and isinstance(icon.get("src"), str) and icon["src"]
    ]


def _site_icon(
    extracted: dict[str, Any],
    *,
    max_bytes: int | None,
) -> tuple[str, int] | None:
    """A site's own icon when it has no og:image (0210): manifest, then apple-touch."""
    manifest_url = _text(extracted, "manifestUrl")
    page_icons = extracted.get("icons")
    candidates = [
        _largest_icon(_manifest_icons(manifest_url)) if manifest_url else None,
        _largest_icon(
            [
                (icon["url"], icon.get("sizes"))
                for icon in page_icons
                if isinstance(icon, dict) and isinstance(icon.get("url"), str)
            ],
        )
        if isinstance(page_icons, list)
        else None,
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        icon_url, edge = candidate
        try:
            stored = _store_fetched(icon_url, max_bytes=max_bytes, want="image/")
        except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
            logger.info("portfolio resolve icon fetch failed for %s: %s", icon_url, exc)
            continue
        if stored and stored.get("fileUrl"):
            return stored["fileUrl"], edge
    return None


def _resolve_site(
    url: str,
    extracted: dict[str, Any],
    *,
    max_bytes: int | None,
) -> dict[str, Any]:
    """A page to visit (0210): a link only, its host as outlet, no date."""
    body: dict[str, Any] = {"state": STATE_OK, "kind": "site", "outlet": _host(url)}
    title = _text(extracted, "title")
    if title:
        body["title"] = site_title(title, _text(extracted, "siteName"), url)
    image = _page_image(extracted, max_bytes=max_bytes)
    if image:
        body["imageUrl"] = image
    else:
        icon = _site_icon(extracted, max_bytes=max_bytes)
        if icon:
            body["imageUrl"], body["iconSize"] = icon
    return body


def _resolve_page(url: str, kind: str, *, max_bytes: int | None) -> dict[str, Any]:
    """A page: its facts, its image, and for an article the html of the copy.

    A page that reads as a site to visit goes to ``_resolve_site`` instead (0210).
    """
    body: dict[str, Any] = {"kind": kind, "outlet": _host(url)}
    try:
        extracted = extract_article(url, allow_empty=True)
    except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
        status = _upstream_status(exc)
        logger.info("portfolio resolve extract failed for %s: %s", url, exc)
        body["state"] = STATE_GONE if status in GONE_STATUSES else STATE_UNREADABLE
        return body

    if kind == "page" and is_site(extracted, url):
        return _resolve_site(url, extracted, max_bytes=max_bytes)

    body.update(_page_facts(extracted, url))
    image = _page_image(extracted, max_bytes=max_bytes)
    if image:
        body["imageUrl"] = image

    if kind != "page":
        # A player page is a link only (0199).
        body["state"] = STATE_OK
        return body
    html = extracted.get("html")
    if isinstance(html, str) and html.strip():
        body["state"] = STATE_OK
        body["html"] = html
    else:
        body["state"] = STATE_UNREADABLE
    return body


def _resolve_file(url: str, kind: str, *, max_bytes: int | None) -> dict[str, Any]:
    body: dict[str, Any] = {"kind": kind, "outlet": _host(url)}
    try:
        stored = _store_fetched(url, max_bytes=max_bytes)
    except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
        status = _upstream_status(exc)
        logger.info("portfolio resolve fetch-file failed for %s: %s", url, exc)
        body["state"] = STATE_GONE if status in GONE_STATUSES else STATE_UNREADABLE
        return body
    if stored is None:
        body["state"] = STATE_UNREADABLE
        return body
    body.update(stored)
    body["state"] = STATE_OK
    return body


def resolve_portfolio_url(  # noqa: PLR0911
    url: str,
    *,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """What a link is and what we can keep of it.

    ``state`` is ``ok``, ``unreadable`` (paywalled, blocked, no body we can extract) or
    ``gone`` (404/410). ``kind`` is ``page``, ``site``, ``image``, ``video``,
    ``audio`` or ``document`` (0198, 0210). A site keeps no copy and reports
    ``iconSize`` when its image is its own icon. Files over ``max_bytes`` report
    ``fileBytes`` without a ``fileUrl``.
    """
    player = PLAYER_KINDS.get(_host(url))
    if player:
        return _resolve_page(url, player, max_bytes=max_bytes)

    try:
        classified = classify_url(url)
    except (httpx.HTTPError, TypeError, ValueError) as exc:
        logger.info("portfolio resolve classify failed for %s: %s", url, exc)
        return {"state": STATE_UNREADABLE, "kind": "page", "outlet": _host(url)}

    status = classified.get("status")
    if status in GONE_STATUSES:
        return {"state": STATE_GONE, "kind": "page", "outlet": _host(url)}

    media_class = classified.get("class")
    content_type = classified.get("contentType")
    content_type = content_type if isinstance(content_type, str) else ""
    final_url = classified.get("finalUrl")
    final_url = final_url if isinstance(final_url, str) and final_url else url

    if media_class == "image":
        return _resolve_file(url, "image", max_bytes=max_bytes)
    if media_class == "audio":
        return _resolve_file(url, "audio", max_bytes=max_bytes)
    if media_class == "video":
        # Video is a link only until we hold files that large (0199).
        return {
            "state": STATE_OK,
            "kind": "video",
            "outlet": _host(url),
            "contentType": content_type,
        }
    if _is_pdf(content_type, final_url):
        return _resolve_file(url, "document", max_bytes=max_bytes)
    if media_class == "html" or classified.get("error"):
        # Some sites refuse HEAD but serve GET; extract decides for them.
        return _resolve_page(url, "page", max_bytes=max_bytes)
    return {"state": STATE_UNREADABLE, "kind": "page", "outlet": _host(url)}
