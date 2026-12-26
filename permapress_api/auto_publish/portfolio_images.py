"""The images a clip's page offers, for the sheet's *Change image* (permapress 0266).

Fetched only when the author presses *Change image*, through the same feed-ingest
fetcher and media proxy as the portfolio resolve (0197, 0210). Nothing here is stored
beyond the proxy's ten minutes: the app saves the one the author picks with the clip.
"""

from __future__ import annotations

import base64
import hashlib
import io
import logging
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urlparse

import httpx
from PIL import Image
from PIL import UnidentifiedImageError

from permapress_api.auto_publish.ingest_client import fetch_remote_file
from permapress_api.auto_publish.ingest_client import page_images
from permapress_api.auto_publish.media_cache import store_media_blob
from permapress_api.auto_publish.portfolio_resolve import GONE_STATUSES
from permapress_api.auto_publish.portfolio_resolve import ICON_MIN_PX
from permapress_api.auto_publish.portfolio_resolve import MEDIA_PROXY_PATH
from permapress_api.auto_publish.portfolio_resolve import STATE_GONE
from permapress_api.auto_publish.portfolio_resolve import STATE_OK
from permapress_api.auto_publish.portfolio_resolve import STATE_UNREADABLE
from permapress_api.auto_publish.portfolio_resolve import _is_host_root
from permapress_api.auto_publish.portfolio_resolve import _manifest_icons
from permapress_api.auto_publish.portfolio_resolve import _square_edge
from permapress_api.auto_publish.portfolio_resolve import _upstream_status

logger = logging.getLogger(__name__)

PREVIEW_SOURCES = ("og:image", "twitter:image", "json-ld")
ICON_SOURCES = ("manifest", "apple-touch-icon", "fluid-icon")
SOURCE_HOME_PAGE = "home-page"
# Where Safari looks when a page names no touch icon. Tried when nothing else is
# offered (0267).
DEFAULT_TOUCH_ICON = "apple-touch-icon.png"
# A body image smaller than this on its shorter side is badges and footer art (0266).
BODY_MIN_PX = 200
MAX_CANDIDATES = 8
# Bounds the fetches behind one press; a page with more images is mostly small ones.
MAX_FETCHES = 16
FETCH_WORKERS = 6
# Query parameters that pick a size or a cache version of one image, not another image:
# ``avatars.githubusercontent.com/u/1?s=64&v=4`` and ``?v=4&size=400`` count once.
SIZE_PARAMS = frozenset(
    {
        "s",
        "size",
        "w",
        "h",
        "width",
        "height",
        "v",
        "resize",
        "fit",
        "crop",
        "q",
        "quality",
        "auto",
        "format",
        "fm",
        "dpr",
    },
)

FETCH_ERRORS = (httpx.HTTPError, TypeError, ValueError, RuntimeError)


@dataclass
class _Ref:
    url: str
    source: str
    width: int | None = None
    height: int | None = None

    @property
    def is_icon(self) -> bool:
        return self.source in ICON_SOURCES


@dataclass
class _Fetched:
    content_type: str
    data: bytes
    width: int | None
    height: int | None


def _image_key(url: str) -> str:
    """One key per image, whatever size or version its URL asks for."""
    parsed = urlparse(url)
    query = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=True)
        if k.lower() not in SIZE_PARAMS
    ]
    return f"{(parsed.hostname or '').lower()}{parsed.path}?{urlencode(query)}"


def _int(value: Any) -> int | None:
    return value if isinstance(value, int) and value > 0 else None


def _largest(refs: list[_Ref], sizes: list[Any]) -> _Ref | None:
    """The icon with the largest declared square, else the first one listed.

    An unsized icon is measured after it is fetched.
    """
    best: _Ref | None = None
    for ref, declared in zip(refs, sizes, strict=True):
        edge = _square_edge(declared)
        if edge and (best is None or (best.width or 0) < edge):
            best = _Ref(ref.url, ref.source, edge, edge)
    return best or (refs[0] if refs else None)


def _refs(listed: dict[str, Any]) -> list[_Ref]:
    """What the page names, in 0266's order: previews, then icons, then the body."""
    by_source: dict[str, list[tuple[_Ref, Any]]] = {}
    for item in listed.get("images") or []:
        if not isinstance(item, dict) or not isinstance(item.get("url"), str):
            continue
        source = item.get("source")
        if not isinstance(source, str):
            continue
        ref = _Ref(
            item["url"],
            source,
            _int(item.get("width")),
            _int(item.get("height")),
        )
        by_source.setdefault(source, []).append((ref, item.get("sizes")))

    manifest_url = listed.get("manifestUrl")
    if isinstance(manifest_url, str) and manifest_url:
        manifest = _manifest_icons(manifest_url)
        # A manifest icon without a declared size isn't used (0210).
        by_source["manifest"] = [
            (_Ref(url, "manifest"), sizes) for url, sizes in manifest if sizes
        ]

    out: list[_Ref] = []
    for source in PREVIEW_SOURCES:
        out.extend(ref for ref, _ in by_source.get(source, []))
    for source in ICON_SOURCES:
        group = by_source.get(source, [])
        icon = _largest([r for r, _ in group], [s for _, s in group])
        if icon:
            out.append(icon)
    out.extend(ref for ref, _ in by_source.get("body", []))
    return out


def _measure(content_type: str, data: bytes) -> tuple[int | None, int | None]:
    if "svg" in content_type.lower():
        return None, None
    try:
        with Image.open(io.BytesIO(data)) as image:
            width, height = image.size
    except UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError:
        return None, None
    return width, height


def _fetch(url: str, max_bytes: int | None) -> _Fetched | None:
    """The image, or None when it can't be fetched or is over ``max_bytes``."""
    try:
        fetched = fetch_remote_file(url, max_bytes=max_bytes)
    except FETCH_ERRORS as exc:
        logger.info("portfolio images fetch failed for %s: %s", url, exc)
        return None
    content_type = fetched.get("contentType")
    b64 = fetched.get("base64")
    if not isinstance(content_type, str) or not content_type.lower().startswith(
        "image/",
    ):
        return None
    data = base64.b64decode(b64) if isinstance(b64, str) else b""
    if not data:
        return None
    width, height = _measure(content_type, data)
    return _Fetched(content_type, data, width, height)


def _too_small(ref: _Ref, width: int, height: int) -> bool:
    if ref.is_icon:
        return min(width, height) < ICON_MIN_PX
    if ref.source == "body":
        return min(width, height) < BODY_MIN_PX
    return False


def _to_fetch(listed: dict[str, Any]) -> tuple[list[_Ref], int]:
    """What to fetch, each image once, and how many declared sizes already skip."""
    skipped = 0
    seen: set[str] = set()
    refs: list[_Ref] = []
    for ref in _refs(listed):
        key = _image_key(ref.url)
        if key in seen:
            continue
        seen.add(key)
        if ref.width and ref.height and _too_small(ref, ref.width, ref.height):
            skipped += 1
            continue
        refs.append(ref)
    return refs[:MAX_FETCHES], skipped


def _offerable(ref: _Ref, got: _Fetched) -> tuple[int, int] | None:
    """The size to offer ``got`` at, or None when it isn't offered."""
    width, height = got.width or ref.width, got.height or ref.height
    if not width or not height:
        return None
    # The icon slot holds a square (0210).
    if ref.is_icon and width != height:
        return None
    return width, height


def _collect(
    listed: dict[str, Any],
    *,
    max_bytes: int | None,
    source: str | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """The candidates a page offers and how many smaller images were skipped."""
    to_fetch, skipped = _to_fetch(listed)
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        fetched = list(pool.map(lambda r: _fetch(r.url, max_bytes), to_fetch))

    candidates: list[dict[str, Any]] = []
    digests: set[str] = set()
    for ref, got in zip(to_fetch, fetched, strict=True):
        size = _offerable(ref, got) if got else None
        if got is None or size is None or len(candidates) >= MAX_CANDIDATES:
            continue
        if _too_small(ref, *size):
            skipped += 1
            continue
        digest = hashlib.sha256(got.data).hexdigest()
        if digest in digests:
            continue
        digests.add(digest)
        stored = store_media_blob(content_type=got.content_type, data=got.data)
        if stored is None:
            continue
        candidates.append(
            {
                "imageUrl": f"{MEDIA_PROXY_PATH}{stored.token}",
                "source": source or ref.source,
                "icon": ref.is_icon,
                "width": size[0],
                "height": size[1],
            },
        )
    return candidates, skipped


def _named(listed: dict[str, Any]) -> set[str]:
    """The images a listing names, by ``_image_key``."""
    return {
        _image_key(item["url"])
        for item in listed.get("images") or []
        if isinstance(item, dict) and isinstance(item.get("url"), str)
    }


def _home_page(url: str) -> str:
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}/"


def portfolio_image_candidates(
    url: str,
    *,
    max_bytes: int | None = None,
) -> dict[str, Any]:
    """The images ``url`` offers for a clip's image, at most eight (0266).

    ``state`` is ``ok``, ``unreadable`` or ``gone`` as in the resolve. Each candidate
    has ``imageUrl`` behind the media proxy, ``source`` (``og:image``,
    ``twitter:image``, ``json-ld``, ``manifest``, ``apple-touch-icon``,
    ``fluid-icon``, ``body`` or ``home-page``), ``icon``, ``width`` and ``height``.
    ``skipped`` counts the smaller images left out. The host's home page is searched
    only when the page offers nothing, and the host's ``/apple-touch-icon.png`` only
    when neither does (0267).
    """
    try:
        listed = page_images(url)
    except FETCH_ERRORS as exc:
        status = _upstream_status(exc)
        logger.info("portfolio images page fetch failed for %s: %s", url, exc)
        state = STATE_GONE if status in GONE_STATUSES else STATE_UNREADABLE
        return {"state": state, "candidates": [], "skipped": 0}

    candidates, skipped = _collect(listed, max_bytes=max_bytes)
    named = _named(listed)
    final_url = listed.get("finalUrl")
    final_url = final_url if isinstance(final_url, str) and final_url else url
    if not candidates and not _is_host_root(final_url):
        home = _home_page(final_url)
        try:
            home_listed = page_images(home)
        except FETCH_ERRORS as exc:
            logger.info("portfolio images home fetch failed for %s: %s", home, exc)
        else:
            named |= _named(home_listed)
            candidates, home_skipped = _collect(
                home_listed,
                max_bytes=max_bytes,
                source=SOURCE_HOME_PAGE,
            )
            skipped += home_skipped
    default_icon = f"{_home_page(final_url)}{DEFAULT_TOUCH_ICON}"
    if not candidates and _image_key(default_icon) not in named:
        candidates, icon_skipped = _collect(
            {"images": [{"url": default_icon, "source": "apple-touch-icon"}]},
            max_bytes=max_bytes,
            source=None if _is_host_root(final_url) else SOURCE_HOME_PAGE,
        )
        skipped += icon_skipped
    return {"state": STATE_OK, "candidates": candidates, "skipped": skipped}
