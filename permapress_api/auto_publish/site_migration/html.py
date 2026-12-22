"""Small HTML readers for Re-publish, on the standard library's parser."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from urllib.parse import urljoin

FEED_TYPES = frozenset({"application/rss+xml", "application/atom+xml"})
_SKIP_TEXT = frozenset({"script", "style", "noscript", "template"})
_VOID = frozenset(
    {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta"}
    | {"param", "source", "track", "wbr"},
)
# Where readers write: comment threads and recent-comment widgets (WordPress,
# Disqus and the like). The link-back check reads only what the site's author wrote.
_READERS = re.compile(r"comment|disqus|replies", re.IGNORECASE)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors: list[tuple[str, list[str]]] = []
        # Anchors and text outside reader-written parts, and not marked ugc.
        self.author_anchors: list[tuple[str, list[str]]] = []
        self.author_text: list[str] = []
        self._stack: list[str] = []
        self._readers_at: int | None = None
        self.link_tags: list[dict[str, str]] = []
        self.metas: list[dict[str, str]] = []
        # Metas before <body> (or </head>): what the page says of itself.
        self.head_metas: list[dict[str, str]] = []
        self._in_body = False
        self.text: list[str] = []
        self._open: list[tuple[str, list[str]]] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = {k.lower(): (v or "") for k, v in attrs}
        if tag in _SKIP_TEXT:
            self._skip += 1
        if tag not in _VOID:
            self._stack.append(tag)
            marks = f"{values.get('id', '')} {values.get('class', '')}"
            if self._readers_at is None and _READERS.search(marks):
                self._readers_at = len(self._stack)
        if tag == "a" and "href" in values:
            anchor: tuple[str, list[str]] = (values["href"], [])
            self.anchors.append(anchor)
            self._open.append(anchor)
            ugc = "ugc" in values.get("rel", "").lower().split()
            if self._readers_at is None and not ugc:
                self.author_anchors.append(anchor)
        elif tag == "link":
            self.link_tags.append(values)
        elif tag == "meta":
            self.metas.append(values)
            if not self._in_body:
                self.head_metas.append(values)
        elif tag == "body":
            self._in_body = True

    def handle_endtag(self, tag: str) -> None:
        if tag == "head":
            self._in_body = True
        if tag in _SKIP_TEXT and self._skip:
            self._skip -= 1
        if tag in self._stack:
            while self._stack and self._stack.pop() != tag:
                pass
            if self._readers_at is not None and len(self._stack) < self._readers_at:
                self._readers_at = None
        if tag == "a" and self._open:
            self._open.pop()

    def handle_data(self, data: str) -> None:
        if self._skip:
            return
        self.text.append(data)
        if self._readers_at is None:
            self.author_text.append(data)
        for _href, parts in self._open:
            parts.append(data)


def _read(html: str) -> _Reader:
    reader = _Reader()
    try:
        reader.feed(html or "")
        reader.close()
    except AssertionError:  # malformed markup the parser gives up on
        pass
    return reader


def _absolute(href: str, base: str) -> str | None:
    href = href.strip()
    if not href or href.startswith(("#", "javascript:", "mailto:", "tel:", "data:")):
        return None
    try:
        return urljoin(base, href)
    except ValueError:
        return None


def _anchors(anchors: list[tuple[str, list[str]]], base: str) -> list[tuple[str, str]]:
    out = []
    for href, parts in anchors:
        url = _absolute(href, base)
        if url:
            out.append((url, " ".join("".join(parts).split())))
    return out


def links(html: str, base: str) -> list[tuple[str, str]]:
    """Every ``<a href>`` as ``(absolute href, its text)``, in page order."""
    return _anchors(_read(html).anchors, base)


def author_links(html: str, base: str) -> list[tuple[str, str]]:
    """As ``links``, leaving out comment threads and links marked ``rel=ugc``."""
    return _anchors(_read(html).author_anchors, base)


def feed_links(html: str, base: str) -> list[str]:
    """Every RSS or Atom ``<link rel=alternate>``, absolute, each once."""
    out: list[str] = []
    for tag in _read(html).link_tags:
        rels = tag.get("rel", "").lower().split()
        kind = tag.get("type", "").split(";")[0].strip().lower()
        if "alternate" in rels and kind in FEED_TYPES:
            url = _absolute(tag.get("href", ""), base)
            if url and url not in out:
                out.append(url)
    return out


def meta_content(html: str, name: str, *, head_only: bool = False) -> str | None:
    """The content of the first ``<meta name=…>`` or ``<meta property=…>`` named so.

    ``head_only`` reads only the metas before ``<body>``, which a post's text can't add.
    """
    wanted = name.lower()
    reader = _read(html)
    for tag in reader.head_metas if head_only else reader.metas:
        if wanted in (tag.get("name", "").lower(), tag.get("property", "").lower()):
            return tag.get("content", "").strip()
    return None


def visible_text(html: str) -> str:
    """The page's text, without scripts and styles, spaces collapsed."""
    return " ".join("".join(_read(html).text).split())


def author_text(html: str) -> str:
    """As ``visible_text``, leaving out comment threads and their widgets."""
    return " ".join("".join(_read(html).author_text).split())
