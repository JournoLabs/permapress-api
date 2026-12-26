"""A Fetcher that serves a dict of pages, for Re-publish tests. No network."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx

from permapress_api.auto_publish.site_migration.fetching import ROBOTS_REFUSED
from permapress_api.auto_publish.site_migration.fetching import Fetched
from permapress_api.auto_publish.site_migration.fetching import Fetcher

if TYPE_CHECKING:
    from permapress_api.auto_publish.site_migration.fetching import Call


def parse_feed(xml: str) -> list[dict]:
    """Stands in for feed-ingest /parse: item links, RSS or Atom."""
    root = ET.fromstring(xml)  # noqa: S314 -- the tests' own fixture XML
    items = []
    for el in root.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        if tag not in ("item", "entry"):
            continue
        link = ""
        for child in el:
            name = child.tag.rsplit("}", 1)[-1]
            if name == "link":
                link = child.get("href") or (child.text or "")
        items.append({"link": link.strip()})
    return items


@dataclass
class Page:
    body: str = ""
    status: int = 200
    content_type: str = "text/html"
    final_url: str | None = None
    page: dict[str, Any] | None = None
    location: str | None = None


@dataclass
class FakeFetcher:
    pages: dict[str, Page | str] = field(default_factory=dict)
    robots: dict[str, str] = field(default_factory=dict)  # host -> robots.txt body
    gets: list[str] = field(default_factory=list)
    inspects: list[str] = field(default_factory=list)
    extracts: list[str] = field(default_factory=list)
    fail_on: dict[str, Exception] = field(default_factory=dict)

    def _one(self, url: str) -> Page:
        if url in self.fail_on:
            raise self.fail_on[url]
        got = self.pages.get(url)
        if got is None:
            return Page(status=404, content_type="text/plain")
        return Page(body=got) if isinstance(got, str) else got

    def _page(self, url: str) -> Page:
        """Follows redirects as feed-ingest does, naming where they ended."""
        current = url
        for _ in range(8):
            p = self._one(current)
            if p.location and 300 <= p.status < 400:  # noqa: PLR2004
                current = urljoin(current, p.location)
                continue
            if current != url and p.final_url is None:
                return Page(p.body, p.status, p.content_type, current, p.page)
            return p
        return Page(status=502)

    @classmethod
    def from_dump(cls, dump: dict[str, Any]) -> FakeFetcher:
        base = dump["base"]
        pages: dict[str, Page | str] = {
            base + key: Page(
                body=route["body"],
                status=route["status"],
                content_type=route["contentType"],
                location=route.get("location"),
            )
            for key, route in dump["routes"].items()
        }
        return cls(pages=pages)

    def allowed(self, url: str) -> bool:
        body = self.robots.get((urlsplit(url).hostname or "").lower())
        if body is None:
            return True
        parser = RobotFileParser()
        parser.parse(body.splitlines())
        parser.modified()
        return parser.can_fetch("PermaPressArchive", url)

    def within_budget(self, url: str, call: Call) -> dict[str, Any]:
        return call(None)

    def get(self, url: str, accept: str | None = None) -> Fetched:
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        self.gets.append(url)
        p = self._page(url)
        ok = 200 <= p.status < 300  # noqa: PLR2004
        return Fetched(
            url,
            p.final_url or url,
            p.status,
            p.content_type,
            p.body if ok else "",
        )

    def inspect(self, url: str) -> Fetched:
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        self.inspects.append(url)
        p = self._page(url)
        ok = 200 <= p.status < 300  # noqa: PLR2004
        return Fetched(
            url,
            p.final_url or url,
            p.status,
            "",
            "",
            p.page if ok else None,
        )

    def extract(self, url: str) -> Fetched:
        """feed-ingest /extract with ``archive``: ``page`` is the extract body."""
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        self.extracts.append(url)
        p = self._page(url)
        ok = 200 <= p.status < 300  # noqa: PLR2004
        return Fetched(
            url,
            p.final_url or url,
            p.status,
            "",
            "",
            p.page if ok else None,
        )


class SlowSidecar:
    """feed-ingest where each read takes its seconds, or stops at the caller's limit."""

    def __init__(self, **seconds: float) -> None:
        self.now = 1_000_000.0
        self.seconds = seconds
        self.timeouts: dict[str, float | None] = {}

    def fetcher(self, **kwargs: Any) -> Fetcher:
        return Fetcher(clock=lambda: self.now, sleep=self.sleep, **kwargs)

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def read(self, name: str, answer: Any):
        def call(url: str, *, timeout: float | None = None) -> Any:
            self.timeouts[name] = timeout
            takes = self.seconds.get(name, 1)
            if timeout is not None and takes > timeout:
                self.now += timeout
                msg = "timed out"
                raise httpx.ReadTimeout(msg)
            self.now += takes
            return answer

        return call
