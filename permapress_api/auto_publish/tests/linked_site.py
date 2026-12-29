"""A fake site and feed for the link-back tests (permapress 0345). No network."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from dataclasses import field
from typing import Any
from unittest import mock

import httpx

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.ingest_client import ParsedFeed
from permapress_api.auto_publish.site_migration import linkback
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.handles.chain import Target

WALLET = "0x00000000000000000000000000000000000000b1"
PUBLICATION = "0x" + "b2" * 32
OTHER_PUBLICATION = "0x" + "c3" * 32
IDENTITY = "0x" + "a1" * 32
ROOT = "https://mag.test/"
FEED = "https://mag.test/feed.xml"
ME = "https://permapress.xyz/identities/ada-a1a1"
LINK = f'<a href="{ME}">Me</a>'


def post(n: int, body: str = "", author: str = "") -> dict[str, Any]:
    url = f"https://mag.test/p{n}"
    item = {"guid": url, "title": f"Post {n}", "link": url, "content": body}
    return {**item, "creator": author} if author else item


@dataclass
class Site:
    """The site as it stands. Change a field and the next check sees it."""

    home: str = LINK
    # What the site answers when it can't be read.
    status: int = 200
    channel_link: str = ROOT
    items: list[dict[str, Any]] = field(default_factory=lambda: [post(1)])
    authors: list[str] = field(default_factory=list)
    # The names on each item. None: one item for each of ``authors``.
    names_by_item: list[list[str]] | None = None
    pages: dict[str, Page | str] = field(default_factory=dict)
    feed_error: Exception | None = None
    final_url: str = ""
    reads: list[FakeFetcher] = field(default_factory=list)
    # check_target, set by ``serve``: whose page a seed uid names.
    chain: Any = None

    @property
    def checks(self) -> int:
        """How many times the site was checked: its home page is read once in each."""
        return sum(ROOT in f.gets for f in self.reads)

    def fetcher(self, **_kwargs: Any) -> Any:
        head = f'<meta name="permapress:seed-uid" content="{IDENTITY}">'
        f = FakeFetcher(
            pages={
                ROOT: Page(self.home, status=self.status),
                ME: f"<html><head>{head}</head></html>",
                **self.pages,
            },
        )
        self.reads.append(f)
        return f

    def fetch(self, url: str, *, timeout: float | None = None) -> tuple[str, str]:
        if self.feed_error is not None:
            raise self.feed_error
        return "<rss/>", self.final_url or url

    def parse(self, xml: str, *, timeout: float | None = None) -> ParsedFeed:
        names_by_item = self.names_by_item
        if names_by_item is None:
            names_by_item = [[name] for name in self.authors]
        names = [name for item in names_by_item for name in item]
        return ParsedFeed(self.items, self.channel_link, names, names_by_item)


NO_ANSWER = httpx.ConnectError("refused")


@contextmanager
def serve(site: Site, settings: Any):
    settings.PERMAPRESS_ENV = "staging"
    settings.PERMAPRESS_SITE_HOSTS = ["permapress.xyz"]
    target = Target(seed_uid=IDENTITY, schema="identity")
    views = "permapress_api.auto_publish"
    with (
        mock.patch.object(linkback, "check_target", return_value=target) as site.chain,
        mock.patch.object(ingest_client, "fetch_feed", site.fetch),
        mock.patch.object(ingest_client, "parse_feed", site.parse),
        mock.patch.object(feed_links, "Fetcher", site.fetcher),
        mock.patch(f"{views}.feed_link_views.Fetcher", site.fetcher),
        mock.patch(f"{views}.views.Fetcher", site.fetcher),
    ):
        yield
