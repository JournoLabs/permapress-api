"""HTTP client for the internal feed-ingest Node sidecar."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

# feed-ingest's own limit on a file (fetchFile.js), past which it answers 413.
MAX_REMOTE_FILE_BYTES = 25 * 1024 * 1024


class FetchRefusedError(Exception):
    """feed-ingest refused the read: a bad scheme or a host that isn't public (400), or,
    for a feed, a body past the size limit (413)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


NOT_A_FEED = "This address didn't return a feed we can read."


class NotAFeedError(TypeError):
    """The address answered with something that isn't a feed. Owners see its text."""

    def __init__(self) -> None:
        super().__init__(NOT_A_FEED)


def _base_url() -> str:
    return str(settings.FEED_INGEST_URL).rstrip("/")


MAPPING_FAILED = "PermaPress couldn't shape this item with the map. Try again."


class MappingFailedError(Exception):
    """feed-ingest failed to map an item. Owners see its text; the log, its cause."""

    def __init__(self) -> None:
        super().__init__(MAPPING_FAILED)


def _mapping_call(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST a step of the map that reads nothing from the author's site, so any failure
    is feed-ingest's own and raises ``MappingFailedError``."""
    try:
        with httpx.Client(timeout=30.0) as client:
            res = client.post(f"{_base_url()}{path}", json=payload)
            res.raise_for_status()
            body = res.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise MappingFailedError from exc
    return body if isinstance(body, dict) else {}


def apply_mapping(
    *,
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
    targets: list[dict[str, str]],
) -> dict[str, Any]:
    payload = {
        "rawItem": raw_item,
        "mappingDocument": mapping_document,
        "targets": targets,
    }
    body = _mapping_call("/apply", payload)
    bag = body.get("propertyBag")
    if not isinstance(bag, dict):
        msg = "feed-ingest /apply returned no propertyBag"
        raise MappingFailedError from TypeError(msg)
    return bag


def assemble_archive(*, head: dict[str, Any], body: str) -> str:
    """The archive document for an assembled html, written by the SPA's code (0177)."""
    payload = _mapping_call("/archive", {"head": head, "body": body})
    html = payload.get("html")
    if not isinstance(html, str):
        msg = "feed-ingest /archive returned no html"
        raise MappingFailedError from TypeError(msg)
    return html


def extract_article(
    url: str,
    *,
    allow_empty: bool = False,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Fetch + Readability extract via feed-ingest /extract.

    With ``allow_empty``, a page whose body can't be extracted comes back with
    ``html: ""`` and the page's metadata instead of an error. An upstream 4xx/5xx raises
    ``httpx.HTTPStatusError`` whose JSON body carries ``upstreamStatus``.
    """
    endpoint = f"{_base_url()}/extract"
    payload: dict[str, Any] = {"url": url}
    if allow_empty:
        payload["allowEmpty"] = True
    with httpx.Client(timeout=_at_most(60.0, timeout)) as client:
        res = client.post(endpoint, json=payload)
        res.raise_for_status()
        body = res.json()
    if not isinstance(body, dict) or not isinstance(body.get("html"), str):
        msg = "feed-ingest /extract returned no html"
        raise TypeError(msg)
    return body


def page_images(url: str) -> dict[str, Any]:
    """Every image a page names, by source, via feed-ingest /page-images (0266).

    ``images`` lists ``url``, ``source`` and any declared ``width``, ``height`` or
    ``sizes``; ``manifestUrl`` names the web manifest. An upstream 4xx/5xx raises
    ``httpx.HTTPStatusError`` whose JSON body carries ``upstreamStatus``.
    """
    endpoint = f"{_base_url()}/page-images"
    with httpx.Client(timeout=60.0) as client:
        res = client.post(endpoint, json={"url": url})
        res.raise_for_status()
        body = res.json()
    if not isinstance(body, dict) or not isinstance(body.get("images"), list):
        msg = "feed-ingest /page-images returned no images"
        raise TypeError(msg)
    return body


def classify_url(url: str, *, timeout: float | None = None) -> dict[str, Any]:
    """HEAD/Range classify via feed-ingest /classify."""
    endpoint = f"{_base_url()}/classify"
    with httpx.Client(timeout=_at_most(30.0, timeout)) as client:
        res = client.post(endpoint, json={"url": url})
        res.raise_for_status()
        body = res.json()
    if not isinstance(body, dict):
        msg = "feed-ingest /classify returned invalid body"
        raise TypeError(msg)
    return body


def fetch_remote_file(
    url: str,
    *,
    max_bytes: int | None = None,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Fetch a file via feed-ingest /fetch-file: ``contentType``, ``byteLength`` and
    the bytes as ``base64``.

    A file over ``max_bytes`` comes back without ``base64``. One over
    ``MAX_REMOTE_FILE_BYTES`` raises ``httpx.HTTPStatusError`` (413) whatever
    ``max_bytes`` is, so a caller that gives none always gets the bytes.
    """
    limit = min(max_bytes or MAX_REMOTE_FILE_BYTES, MAX_REMOTE_FILE_BYTES)
    endpoint = f"{_base_url()}/fetch-file"
    with httpx.Client(timeout=_at_most(90.0, timeout)) as client:
        res = client.post(endpoint, json={"url": url, "maxBytes": limit})
        res.raise_for_status()
        body = res.json()
    if isinstance(body, dict) and "base64" not in body:
        size = body.get("byteLength")
        if isinstance(size, int) and size > limit:
            return body
    if not isinstance(body, dict) or not isinstance(body.get("base64"), str):
        msg = "feed-ingest /fetch-file returned no base64"
        raise TypeError(msg)
    return body


@dataclass(frozen=True)
class ParsedFeed:
    items: list[dict[str, Any]]
    # The address the feed gives as its site's, or "".
    link: str
    # Every name the items credit, each once.
    authors: list[str]
    # The names each item credits, or None from a feed-ingest that doesn't say.
    names_by_item: list[list[str]] | None = None


def parse_feed_xml(
    xml: str,
    *,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    return _items(_parse({"xml": xml}, timeout))


def parse_feed(xml: str, *, timeout: float | None = None) -> ParsedFeed:
    """The feed's items, and the site and names it gives (permapress 0345)."""
    body = _parse({"xml": xml, "site": True}, timeout)
    site = body.get("site")
    if not isinstance(site, dict):
        # Never a feed that names nobody: that would let a link in any post count.
        msg = "feed-ingest /parse returned no site"
        raise TypeError(msg)
    by_item = site.get("credits")
    return ParsedFeed(
        items=_items(body),
        link=str(site.get("link") or ""),
        authors=[str(name) for name in site.get("authors") or []],
        names_by_item=(
            [[str(name) for name in names] for names in by_item]
            if isinstance(by_item, list)
            else None
        ),
    )


def _parse(payload: dict[str, Any], timeout: float | None) -> dict[str, Any]:
    """/parse's answer. A body that isn't a feed (422) or is empty (400) raises
    ``NotAFeedError``. Any other bad status is feed-ingest's own failure, so it names
    neither its address nor a status the feed's site never gave."""
    with httpx.Client(timeout=_at_most(30.0, timeout)) as client:
        res = client.post(f"{_base_url()}/parse", json=payload)
    if res.status_code in (
        httpx.codes.BAD_REQUEST,
        httpx.codes.UNPROCESSABLE_ENTITY,
    ):
        raise NotAFeedError
    try:
        res.raise_for_status()
    except httpx.HTTPStatusError as exc:
        msg = "PermaPress couldn't read the feed just now."
        raise httpx.TransportError(msg) from exc
    body = res.json()
    return body if isinstance(body, dict) else {}


def _items(body: dict[str, Any]) -> list[dict[str, Any]]:
    items = body.get("items")
    if not isinstance(items, list):
        raise NotAFeedError
    return [item for item in items if isinstance(item, dict)]


def fetch_feed_xml(feed_url: str, *, timeout: float | None = None) -> str:
    """The feed's XML; ``fetch_feed`` says what it raises."""
    return fetch_feed(feed_url, timeout=timeout)[0]


def why_unreadable(exc: Exception) -> str:
    """Why a feed couldn't be read, as the end of a sentence for its owner."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"it answered {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "it didn't answer in time"
    if isinstance(exc, httpx.HTTPError):
        return "it couldn't be reached"
    if isinstance(exc, FetchRefusedError):
        return exc.reason
    return "it isn't a feed we can read"


def fetch_feed(feed_url: str, *, timeout: float | None = None) -> tuple[str, str]:
    """Fetch remote RSS/Atom XML via feed-ingest /fetch-feed (preview, poll, Turn on,
    Run test), which connects only to public addresses. The address after any redirects
    comes with it.

    An address or a size feed-ingest refuses raises ``FetchRefusedError``. The feed's
    own failures raise what a direct GET would: ``httpx.HTTPStatusError`` with its
    status, ``httpx.ReadTimeout`` or ``httpx.TransportError``. Owners see their text.
    """
    with httpx.Client(timeout=_at_most(30.0, timeout)) as client:
        res = client.post(f"{_base_url()}/fetch-feed", json={"url": feed_url})
    try:
        body = res.json()
    except ValueError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    if res.is_success:
        xml = body.get("xml")
        if not isinstance(xml, str):
            msg = "feed-ingest /fetch-feed returned no xml"
            raise TypeError(msg)
        return xml, str(body.get("finalUrl") or feed_url)

    reason = str(body.get("error") or "")
    if res.status_code in (
        httpx.codes.BAD_REQUEST,
        httpx.codes.REQUEST_ENTITY_TOO_LARGE,
    ):
        raise FetchRefusedError(reason or "The address was refused.")
    upstream = body.get("upstreamStatus")
    if isinstance(upstream, int) and not isinstance(upstream, bool):
        msg = f"The feed answered {upstream}"
        raise httpx.HTTPStatusError(
            msg,
            request=res.request,
            response=httpx.Response(upstream, request=res.request),
        )
    if res.status_code == httpx.codes.GATEWAY_TIMEOUT:
        msg = "The feed didn't answer in time"
        raise httpx.ReadTimeout(msg)
    raise httpx.TransportError(reason or "The feed couldn't be reached")


def _at_most(own: float, timeout: float | None) -> float:
    """A read's own timeout, or the caller's when that is shorter."""
    return own if timeout is None else min(own, timeout)


def _archive_read(
    path: str,
    payload: dict[str, Any],
    timeout: float | None,
) -> dict[str, Any]:
    """POST a Re-publish read; a 400 is a refusal, any other error raises."""
    with httpx.Client(timeout=_at_most(30.0, timeout)) as client:
        res = client.post(f"{_base_url()}{path}", json=payload)
    if res.status_code == httpx.codes.BAD_REQUEST:
        try:
            reason = str(res.json().get("error") or "")
        except ValueError:
            reason = ""
        raise FetchRefusedError(reason or "The address was refused.")
    res.raise_for_status()
    body = res.json()
    if not isinstance(body, dict) or not isinstance(body.get("status"), int):
        msg = f"feed-ingest {path} returned no status"
        raise TypeError(msg)
    return body


def fetch_text(
    url: str,
    accept: str | None = None,
    *,
    timeout: float | None = None,
) -> dict[str, Any]:
    """Re-publish's raw read via feed-ingest /fetch-text.

    ``{ status, finalUrl, contentType, retryAfter, body }`` for any upstream answer;
    ``body`` is empty unless the status is 2xx.
    """
    payload: dict[str, Any] = {"url": url}
    if accept:
        payload["accept"] = accept
    return _archive_read("/fetch-text", payload, timeout)


def inspect_page(url: str, *, timeout: float | None = None) -> dict[str, Any]:
    """Re-publish's Inspect via feed-ingest /inspect: ``{ status, finalUrl, retryAfter,
    page }``, ``page`` null unless the status is 2xx."""
    return _archive_read("/inspect", {"url": url}, timeout)


def extract_for_archive(url: str, *, timeout: float | None = None) -> dict[str, Any]:
    """A Re-publish post's body at its turn, via feed-ingest /extract under the archive
    user agent: ``{ status, finalUrl, page }``, ``page`` the extract body on 200.

    An upstream failure is ``{ status, finalUrl, retryAfter, page: None }`` with the
    page's own status; a refused URL (400) raises ``FetchRefusedError``; any other
    feed-ingest error raises ``httpx.HTTPStatusError``.
    """
    with httpx.Client(timeout=_at_most(60.0, timeout)) as client:
        res = client.post(
            f"{_base_url()}/extract",
            json={"url": url, "archive": True, "allowEmpty": True},
        )
    try:
        body = res.json()
    except ValueError:
        body = {}
    if res.status_code == httpx.codes.BAD_REQUEST:
        reason = str(body.get("error") or "") if isinstance(body, dict) else ""
        raise FetchRefusedError(reason or "The address was refused.")
    upstream = body.get("upstreamStatus") if isinstance(body, dict) else None
    if res.is_error and isinstance(upstream, int) and not isinstance(upstream, bool):
        return {
            "status": upstream,
            "finalUrl": str(body.get("finalUrl") or url),
            "retryAfter": body.get("retryAfter"),
            "page": None,
        }
    res.raise_for_status()
    if not isinstance(body, dict) or not isinstance(body.get("html"), str):
        msg = "feed-ingest /extract returned no html"
        raise TypeError(msg)
    return {
        "status": res.status_code,
        "finalUrl": body.get("finalUrl") or url,
        "page": body,
    }
