"""Discovery: every public post URL a Re-publish can find on the site.

Sources run in order and their URLs are unioned: the platform's own index (Substack's
archive API, Ghost's and WordPress's post sitemaps), sitemaps, the feed and its pages,
and a bounded crawl. The author may add listing pages and pasted URLs, which run alone.
Each step reads at most one page and saves the cursor, so a task that stops at its
deadline (or is killed) resumes where it was and adds no candidate twice.
"""

from __future__ import annotations

import copy
import json
import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.item_updates import new_feed_on_change
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import robots_reason
from permapress_api.auto_publish.site_migration.html import feed_links
from permapress_api.auto_publish.site_migration.html import links
from permapress_api.auto_publish.site_migration.html import meta_content
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import site_label

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from permapress_api.auto_publish.site_migration.fetching import Fetched

logger = logging.getLogger(__name__)

SOURCES = ("platform", "sitemap", "feed-page", "crawl")
EXTRA_SOURCES = ("listing", "pasted")
TASK_DEADLINE_S = 45
# Runs in a row that end without progress (busy, too slow, an error) before giving up.
MAX_STALLS = 10
STALL_RETRY_S = 60
URL_MAX = 2048

SUBSTACK_PAGE = 50
SITEMAP_MAX_DEPTH = 3
SITEMAP_MAX_FILES = 50
CRAWL_MAX_DEPTH = 3

XML_ACCEPT = "application/xml, text/xml;q=0.9, */*;q=0.5"
FEED_ACCEPT = (
    "application/rss+xml, application/atom+xml, application/xml;q=0.9, */*;q=0.5"
)
HTML_ACCEPT = "text/html,application/xhtml+xml;q=0.9,*/*;q=0.5"
JSON_ACCEPT = "application/json"

# Child sitemaps of these kinds hold no posts.
_NOT_POSTS_SITEMAP = re.compile(r"(tag|author|categor(?:y|ies)|user|page)s?\b", re.I)
_WP_POST_SITEMAP = re.compile(r"/wp-sitemap-posts-post-\d+\.xml$")
_LISTING = re.compile(
    r"(/page/\d+/?$|/tags?/|/category/|/categories/|/authors?/|/archives?(/|$)"
    r"|[?&]page=\d|[?&]paged=\d)",
    re.I,
)
_FILE_EXT = re.compile(r"\.([a-z0-9]{1,5})$", re.I)
_PAGE_EXTS = frozenset({"html", "htm", "php", "asp", "aspx", "shtml"})
_FEED_PATH = re.compile(
    r"(/feed|/rss|/atom|\.rss|\.atom|feed\.xml|rss\.xml|atom\.xml)/?$",
)
_ABOUT_PATH = re.compile(r"/about(-us|-me)?/?$", re.I)
_NEXT_LINK = re.compile(r"<(?:atom:)?link\b[^>]*>", re.I)
_ATTR = re.compile(r'(\w+)\s*=\s*["\']([^"\']*)["\']')

SOURCE_NAME = {"crawl": "crawl", "listing": "listing", "pasted": "pasted"}


class SiteUnreadableError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class SitemapRefusedError(ValueError):
    pass


# --- starting ---------------------------------------------------------------


def initial_cursor(extra: dict[str, Any] | None = None) -> dict[str, Any]:
    if extra:
        pending = [
            {"source": name, "urls": list(extra.get(name) or [])}
            for name in EXTRA_SOURCES
            if extra.get(name)
        ]
    else:
        pending = [{"source": name} for name in SOURCES]
    return {"pending": pending, "current": None}


def start_discovery(migration: Migration, extra: dict[str, Any] | None = None) -> None:
    """Set the cursor (every source, or only the author's extra ones); queue."""
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    migration.discovery_cursor = initial_cursor(extra)
    migration.status = Migration.Status.DISCOVERING
    migration.save(update_fields=["discovery_cursor", "status", "updated_at"])
    tasks.discover_migration.delay(migration.pk)


def restart_failed(migration: Migration) -> bool:
    """Read the site again after a discovery that failed; the link-back had passed.

    False, changing nothing, for any other Re-publish.
    """
    if (
        migration.status != Migration.Status.FAILED
        or migration.linkback_state != Migration.LinkbackState.PASSED
    ):
        return False
    migration.failure = ""
    migration.save(update_fields=["failure", "updated_at"])
    start_discovery(migration)
    return True


def add_sources(migration: Migration, extra: dict[str, Any]) -> None:
    """Read the author's extra sources: queued into a running discovery, else started.

    A running task saves the cursor it holds, so entries put straight into
    ``pending`` would be lost; it takes ``queued`` under the row lock instead.
    """
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    entries = initial_cursor(extra)["pending"]
    with transaction.atomic():
        row = Migration.objects.select_for_update().get(pk=migration.pk)
        if row.status == Migration.Status.DISCOVERING and row.discovery_cursor:
            row.discovery_cursor.setdefault("queued", []).extend(entries)
            row.save(update_fields=["discovery_cursor", "updated_at"])
            start = False
        else:
            row.discovery_cursor = {"pending": entries, "current": None}
            row.status = Migration.Status.DISCOVERING
            row.save(update_fields=["discovery_cursor", "status", "updated_at"])
            start = True
    migration.discovery_cursor = row.discovery_cursor
    migration.status = row.status
    if start:
        transaction.on_commit(lambda: tasks.discover_migration.delay(migration.pk))


def detect_platform(html: str) -> str:
    generator = (meta_content(html, "generator") or "").lower()
    if generator.startswith("ghost"):
        return Migration.Platform.GHOST
    if "substackcdn.com" in html:
        return Migration.Platform.SUBSTACK
    if generator.startswith("wordpress") or "/wp-content/" in html:
        return Migration.Platform.WORDPRESS
    return Migration.Platform.NONE


# --- candidates and the log -------------------------------------------------


def _log_entry(migration: Migration, source: str, url: str = "") -> dict[str, Any]:
    for entry in migration.discovery_log:
        if entry.get("source") == source:
            if url and not entry.get("url"):
                entry["url"] = url
            return entry
    entry = {"source": source, "url": url, "found": 0, "added": 0, "error": ""}
    migration.discovery_log.append(entry)
    return entry


def _save_log(migration: Migration) -> None:
    migration.save(update_fields=["discovery_log", "updated_at"])


def add_candidates(migration: Migration, urls: Iterable[str], source: str) -> int:
    """Keep the in-scope URLs, canonicalised, up to ``MIGRATION_MAX_CANDIDATES``."""
    given = list(urls)
    entry = _log_entry(migration, source)
    entry["found"] = int(entry.get("found") or 0) + len(given)
    by_canonical: dict[str, str] = {}
    for url in given:
        if len(url) > URL_MAX or not in_scope(url, migration.scope):
            continue
        canonical = canonicalize(url, migration.scope)
        if len(canonical) <= URL_MAX:
            by_canonical.setdefault(canonical, url)
    added = 0
    if by_canonical:
        with transaction.atomic():
            # Taken in order, so two sources can't both fill the last places.
            Migration.objects.select_for_update().filter(pk=migration.pk).first()
            have = set(
                migration.candidates.filter(
                    canonical_url__in=list(by_canonical),
                ).values_list("canonical_url", flat=True),
            )
            room = int(settings.MIGRATION_MAX_CANDIDATES) - migration.candidates.count()
            new = [c for c in by_canonical if c not in have]
            if len(new) > room:
                entry["capped"] = True
            new = new[: max(room, 0)]
            MigrationCandidate.objects.bulk_create(
                [
                    MigrationCandidate(
                        migration=migration,
                        url=by_canonical[c],
                        canonical_url=c,
                        discovered_by=source,
                    )
                    for c in new
                ],
                ignore_conflicts=True,
            )
            added = len(new)
    entry["added"] = int(entry.get("added") or 0) + added
    _save_log(migration)
    return added


# --- URL helpers ------------------------------------------------------------


def _origin_root(scope: str) -> str:
    parts = urlsplit(scope)
    return f"{parts.scheme}://{parts.netloc}/"


def _same_site(url: str, scope: str) -> bool:
    return in_scope(url, _origin_root(scope))


def _is_listing(url: str) -> bool:
    parts = urlsplit(url)
    return bool(
        _LISTING.search(parts.path + ("?" + parts.query if parts.query else "")),
    )


def _is_file(path: str) -> bool:
    match = _FILE_EXT.search(path.rsplit("/", 1)[-1])
    return match is not None and match.group(1).lower() not in _PAGE_EXTS


def _keepable(url: str, scope: str) -> bool:
    """A same-scope page that may be a post: not the root, About, a feed, a file."""
    if not in_scope(url, scope) or _is_listing(url):
        return False
    path = urlsplit(url).path or "/"
    if canonicalize(url, scope) == canonicalize(scope, scope):
        return False
    lowered = path.lower()
    return not (
        _ABOUT_PATH.search(lowered)
        or _FEED_PATH.search(lowered)
        or _is_file(lowered)
        or lowered.endswith(("/robots.txt", ".xml"))
    )


def _with_query(url: str, **params: str) -> str:
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in params]
    query.extend(params.items())
    return urlunsplit(parts._replace(query=urlencode(query)))


def _local(tag: str) -> str:
    return tag.rsplit("}", 1)[-1]


def parse_sitemap(body: str) -> tuple[str, list[str]]:
    """``("index" | "urlset", locs)``. Refuses DTDs, so no entity is ever expanded."""
    head = body[:4096].lower()
    if "<!doctype" in head or "<!entity" in body.lower():
        msg = "A sitemap with a DOCTYPE is refused."
        raise SitemapRefusedError(msg)
    try:
        root = ET.fromstring(body)  # noqa: S314 -- DTDs refused above
    except ET.ParseError as exc:
        msg = "The sitemap isn't XML."
        raise SitemapRefusedError(msg) from exc
    locs = [
        el.text.strip() for el in root.iter() if _local(el.tag) == "loc" and el.text
    ]
    return ("index" if _local(root.tag) == "sitemapindex" else "urlset", locs)


def _next_feed_page(body: str) -> str | None:
    for tag in _NEXT_LINK.findall(body):
        attrs = {k.lower(): v for k, v in _ATTR.findall(tag)}
        if attrs.get("rel", "").lower() == "next" and attrs.get("href"):
            return attrs["href"]
    return None


# --- the run ----------------------------------------------------------------


class _Run:
    def __init__(self, migration: Migration, fetcher: Fetcher) -> None:
        self.m = migration
        self.f = fetcher
        self.scope = migration.scope
        saved: dict[str, Any] | None = migration.discovery_cursor
        self.cursor: dict[str, Any] = (
            copy.deepcopy(saved) if saved else {"pending": [], "current": None}
        )

    def save_cursor(self, *, done: bool = False) -> bool:
        """Save the cursor, taking any sources queued meanwhile; True when done."""
        with transaction.atomic():
            saved = (
                Migration.objects.select_for_update()
                .filter(pk=self.m.pk)
                .values_list("discovery_cursor", flat=True)
                .first()
            )
            queued = (saved or {}).get("queued") or []
            if queued:
                self.cursor.setdefault("pending", []).extend(queued)
                done = False
            self.cursor.pop("queued", None)
            self.m.discovery_cursor = None if done else copy.deepcopy(self.cursor)
            self.m.save(update_fields=["discovery_cursor", "updated_at"])
        return done

    def read(self, url: str, accept: str, log: str) -> Fetched | None:
        """One read; None (with the error logged) when the URL was refused."""
        try:
            return self.f.get(url, accept)
        except ingest_client.FetchRefusedError as exc:
            _log_entry(self.m, log)["error"] = f"{url}: {exc.reason}"
            _save_log(self.m)
            return None

    def keep(self, urls: Iterable[str], source: str) -> int:
        """Candidates from in-scope URLs robots.txt allows; all count as found."""
        given = list(urls)
        # In scope first: robots.txt is only ever read for the site's own host.
        allowed = [u for u in given if in_scope(u, self.scope) and self.f.allowed(u)]
        added = add_candidates(self.m, allowed, source)
        if len(given) != len(allowed):
            entry = _log_entry(self.m, source)
            entry["found"] = int(entry["found"]) + len(given) - len(allowed)
            _save_log(self.m)
        return added

    def note_error(self, source: str, error: str) -> None:
        _log_entry(self.m, source)["error"] = error
        _save_log(self.m)

    def note_unread(self, source: str, url: str, got: Fetched) -> None:
        self.note_error(
            source,
            robots_reason(site_label(self.scope), url)
            if got.refused_by_robots
            else f"{url} answered {got.status}",
        )

    # --- platform ------------------------------------------------------------

    def platform(self, state: dict[str, Any]) -> bool:
        step = state.get("step", "home")
        if step == "home":
            return self.home(state)
        if step == "substack":
            return self.substack(state)
        return self.sitemap_files(state, "sitemap")

    def home(self, state: dict[str, Any]) -> bool:
        try:
            got = self.f.get(self.scope, HTML_ACCEPT)
        except ingest_client.FetchRefusedError as exc:
            raise SiteUnreadableError(exc.reason) from exc
        if got.refused_by_robots:
            msg = "its robots.txt doesn't let PermaPressArchive read it"
            raise SiteUnreadableError(msg)
        if not got.ok:
            msg = f"the site answered {got.status}"
            raise SiteUnreadableError(msg)
        if not in_scope(got.final_url, self.scope):
            host = urlsplit(got.final_url).hostname or got.final_url
            msg = f"it sends readers to {host}"
            raise SiteUnreadableError(msg)
        platform = detect_platform(got.body)
        self.m.platform = platform
        self.m.save(update_fields=["platform", "updated_at"])
        self.cursor["feeds"] = [
            u for u in feed_links(got.body, got.final_url) if _same_site(u, self.scope)
        ]
        if platform == Migration.Platform.SUBSTACK:
            state.update(step="substack", offset=0)
            return False
        if platform == Migration.Platform.GHOST:
            state.update(step="files", queue=[[f"{self.scope}sitemap-posts.xml", 0]])
            return False
        if platform == Migration.Platform.WORDPRESS:
            state.update(
                step="files",
                queue=[[f"{self.scope}wp-sitemap.xml", 0]],
                posts_only=True,
            )
            return False
        return True

    def substack(self, state: dict[str, Any]) -> bool:
        offset = int(state.get("offset") or 0)
        url = (
            f"{self.scope}api/v1/archive?sort=new&offset={offset}&limit={SUBSTACK_PAGE}"
        )
        _log_entry(self.m, "substack-archive", url)
        got = self.read(url, JSON_ACCEPT, "substack-archive")
        if got is None or not got.ok:
            if got is not None:
                self.note_unread("substack-archive", url, got)
            return True
        try:
            rows = json.loads(got.body)
        except ValueError:
            self.note_error("substack-archive", f"{url} isn't JSON")
            return True
        if not isinstance(rows, list) or not rows:
            return True
        urls = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            url_of = row.get("canonical_url")
            if not url_of and row.get("slug"):
                url_of = f"{self.scope}p/{row['slug']}"
            if isinstance(url_of, str) and url_of:
                urls.append(url_of)
        if not self.keep(urls, "substack-archive"):
            # Nothing new, or the cap reached: an archive that repeats itself ends.
            return True
        state["offset"] = offset + len(rows)
        return False

    # --- sitemaps ------------------------------------------------------------

    def sitemap(self, state: dict[str, Any]) -> bool:
        if "step" not in state:
            _log_entry(self.m, "sitemap")
            _save_log(self.m)
        if state.get("step", "robots") == "robots":
            root = _origin_root(self.scope)
            queue: list[list[Any]] = []
            got = self.read(f"{root}robots.txt", "text/plain", "sitemap")
            if got is not None and got.ok:
                for line in got.body.splitlines():
                    key, _, value = line.partition(":")
                    if key.strip().lower() == "sitemap" and value.strip():
                        queue.append([value.strip(), 0])
            if not any(u == f"{root}sitemap.xml" for u, _ in queue):
                queue.append([f"{root}sitemap.xml", 0])
            state.update(step="files", queue=queue)
            return False
        return self.sitemap_files(state, "sitemap")

    def sitemap_files(self, state: dict[str, Any], log: str) -> bool:
        queue: list[list[Any]] = state.setdefault("queue", [])
        read: list[str] = self.cursor.setdefault("sitemaps_read", [])
        while queue:
            url, depth = queue.pop(0)
            if url in read or not _same_site(url, self.scope):
                continue
            if len(read) >= SITEMAP_MAX_FILES:
                queue.clear()
                break
            read.append(url)
            _log_entry(self.m, log, url)
            got = self.read(url, XML_ACCEPT, log)
            if got is None or not got.ok:
                return not queue
            try:
                kind, locs = parse_sitemap(got.body)
            except SitemapRefusedError as exc:
                self.note_error(log, f"{url}: {exc}")
                return not queue
            if kind == "index":
                if depth + 1 <= SITEMAP_MAX_DEPTH:
                    queue.extend(
                        [loc, depth + 1]
                        for loc in locs
                        if self._child_sitemap_wanted(loc, state)
                    )
            else:
                self.keep(locs, log)
            return not queue
        return True

    @staticmethod
    def _child_sitemap_wanted(loc: str, state: dict[str, Any]) -> bool:
        name = urlsplit(loc).path.rsplit("/", 1)[-1].lower()
        if state.get("posts_only"):
            return bool(_WP_POST_SITEMAP.search(urlsplit(loc).path))
        if _NOT_POSTS_SITEMAP.search(name):
            return "post" in name and "page" not in name
        return True

    # --- the feed ------------------------------------------------------------

    def feed_page(self, state: dict[str, Any]) -> bool:
        if "queue" not in state:
            pipeline = self.m.pipeline
            feeds = (
                [pipeline.feed_url] if pipeline else list(self.cursor.get("feeds", []))
            )
            state.update(queue=feeds, url=None, page=1, seen=[])
            _log_entry(self.m, "feed-page", feeds[0] if feeds else "")
            _save_log(self.m)
        if not state.get("url"):
            if not state["queue"]:
                return True
            state.update(url=state["queue"].pop(0), page=1, seen=[])
        url = state["url"]
        got = self.read(url, FEED_ACCEPT, "feed-page")
        if got is None or not got.ok:
            if got is not None and not got.refused_by_robots:
                self.note_unread("feed-page", url, got)
            state["url"] = None
            return not state["queue"]
        try:
            items = ingest_client.parse_feed_xml(got.body)
        except Exception as exc:  # noqa: BLE001 -- any unreadable feed is skipped
            self.note_error("feed-page", f"{url}: {exc}")
            state["url"] = None
            return not state["queue"]
        self.found_feed(state["url"] if state["page"] == 1 else None)
        item_links = [str(i.get("link") or "").strip() for i in items]
        item_links = [u for u in item_links if u]
        seen = set(state["seen"])
        fresh = [u for u in item_links if u not in seen]
        state["seen"] = [*state["seen"], *fresh]
        self.keep(fresh, "feed-page")
        next_url = self._next_page(got, state)
        cap = int(settings.MIGRATION_MAX_CRAWL_PAGES)
        if fresh and next_url and state["page"] < cap:
            state.update(url=next_url, page=state["page"] + 1)
        else:
            state["url"] = None
        return not state["url"] and not state["queue"]

    def _next_page(self, got: Fetched, state: dict[str, Any]) -> str | None:
        href = _next_feed_page(got.body)
        if href:
            nxt = urljoin(got.final_url, href)
            return nxt if _same_site(nxt, self.scope) or self.m.pipeline else None
        if self.m.platform == Migration.Platform.WORDPRESS:
            return _with_query(state["url"], paged=str(state["page"] + 1))
        return None

    def found_feed(self, feed_url: str | None) -> None:
        if not feed_url:
            return
        entry = _log_entry(self.m, "feed-page")
        if entry.get("feed"):
            return
        entry["feed"] = feed_url
        if self.m.pipeline_id is None:
            self.m.pipeline = FeedPipeline.objects.create(
                chain_id=self.m.chain_id,
                wallet_address=self.m.wallet_address,
                publication_seed_uid=self.m.publication_seed_uid,
                feed_url=feed_url,
                enabled=False,
                on_item_change=new_feed_on_change(),
            )
            self.m.save(update_fields=["pipeline", "updated_at"])
        _save_log(self.m)

    # --- the crawl -----------------------------------------------------------

    def crawl(self, state: dict[str, Any]) -> bool:
        if "frontier" not in state:
            state.update(
                frontier=[[self.scope, 0]],
                seen=[canonicalize(self.scope, self.scope)],
                fetched=0,
            )
            _log_entry(self.m, "crawl", self.scope)
            _save_log(self.m)
        frontier: list[list[Any]] = state["frontier"]
        cap = int(settings.MIGRATION_MAX_CRAWL_PAGES)
        if not frontier or state["fetched"] >= cap:
            return True
        index = next((i for i, (u, _) in enumerate(frontier) if _is_listing(u)), 0)
        url, depth = frontier[index]
        got = self.read(url, HTML_ACCEPT, "crawl")
        frontier.pop(index)
        state["fetched"] += 1
        if got is not None and got.ok and in_scope(got.final_url, self.scope):
            if "html" in got.content_type.lower() or not got.content_type:
                self._crawl_links(got, depth, state)
        return not frontier or state["fetched"] >= cap

    def _crawl_links(self, got: Fetched, depth: int, state: dict[str, Any]) -> None:
        seen = set(state["seen"])
        keep: list[str] = []
        for raw, _text in links(got.body, got.final_url):
            href = raw.split("#", 1)[0]
            if not in_scope(href, self.scope):
                continue
            canonical = canonicalize(href, self.scope)
            if canonical in seen:
                continue
            seen.add(canonical)
            state["seen"].append(canonical)
            listing = _is_listing(href)
            if not listing and not _keepable(href, self.scope):
                continue
            if not listing:
                keep.append(href)
            # Paging through a listing isn't a step away from it: a long archive's
            # oldest posts are many pages in. MIGRATION_MAX_CRAWL_PAGES still bounds it.
            step = depth if listing and _is_listing(got.final_url) else depth + 1
            if step <= CRAWL_MAX_DEPTH:
                state["frontier"].append([href, step])
        self.keep(keep, "crawl")

    # --- the author's extra sources ------------------------------------------

    def listing(self, state: dict[str, Any]) -> bool:
        urls: list[str] = state.setdefault("urls", [])
        if not urls:
            return True
        url = urls[0]
        _log_entry(self.m, "listing", url)
        got = self.read(url, HTML_ACCEPT, "listing")
        urls.pop(0)
        if got is not None and got.ok and in_scope(got.final_url, self.scope):
            found = [
                raw.split("#", 1)[0]
                for raw, _ in links(got.body, got.final_url)
                if _keepable(raw.split("#", 1)[0], self.scope)
            ]
            self.keep(found, "listing")
        elif got is not None:
            self.note_unread("listing", url, got)
        return not urls

    def pasted(self, state: dict[str, Any]) -> bool:
        self.keep(list(state.get("urls") or []), "pasted")
        return True

    # --- the loop ------------------------------------------------------------

    def step(self, state: dict[str, Any]) -> bool:
        handlers: dict[str, Callable[[dict[str, Any]], bool]] = {
            "platform": self.platform,
            "sitemap": self.sitemap,
            "feed-page": self.feed_page,
            "crawl": self.crawl,
            "listing": self.listing,
            "pasted": self.pasted,
        }
        handler = handlers.get(state.get("source", ""))
        return True if handler is None else handler(state)

    def run(self, deadline: float, clock: Callable[[], float]) -> bool:
        while True:
            if self.cursor.get("current") is None:
                if not self.cursor.get("pending") and self.save_cursor(done=True):
                    return True
                self.cursor["current"] = self.cursor["pending"].pop(0)
            if clock() >= deadline:
                return False
            # The step works on a copy: if it raises, the saved cursor is unchanged.
            state = copy.deepcopy(self.cursor["current"])
            done = self.step(state)
            self.cursor["current"] = None if done else state
            self.save_cursor()


def run_discovery(
    migration: Migration,
    fetcher: Fetcher,
    deadline: float,
    *,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """Work through the cursor until ``deadline``; True when nothing is pending."""
    return _Run(migration, fetcher).run(deadline, clock)


def _run_once(migration: Migration) -> bool | None:
    """One run to the deadline: done or not, or None when it stopped (re-queued)."""
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    try:
        done = run_discovery(
            migration,
            Fetcher(),
            time.monotonic() + TASK_DEADLINE_S,
        )
    except SiteUnreadableError as exc:
        fail(migration, exc)
        return None
    except HostBusyError as exc:
        if not _stall(migration, "the site kept asking us to wait"):
            countdown = max(1, math.ceil(exc.retry_in))
            tasks.discover_migration.apply_async((migration.pk,), countdown=countdown)
        return None
    except SoftTimeLimitExceeded:
        if not _stall(migration, "a page took too long to read"):
            tasks.discover_migration.delay(migration.pk)
        return None
    except Exception:
        logger.exception("Re-publish %s: discovery stopped", migration.pk)
        if not _stall(migration, "something went wrong on our side"):
            tasks.discover_migration.apply_async(
                (migration.pk,),
                countdown=STALL_RETRY_S,
            )
        return None
    return done


def run_task(migration_id: int) -> None:
    """The body of ``discover_migration``."""
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    migration = Migration.objects.on_this_chain().filter(pk=migration_id).first()
    if migration is None or migration.status != Migration.Status.DISCOVERING:
        return
    if migration.discovery_cursor is None:
        migration.discovery_cursor = initial_cursor()
    done = _run_once(migration)
    if done is None:
        return
    _clear_stalls(migration)
    if not done:
        tasks.discover_migration.delay(migration.pk)
        return
    if finish(migration):
        tasks.inspect_migration.delay(migration.pk)


def _stall(migration: Migration, why: str) -> bool:
    """Count a run that ended without progress; True when discovery gave up."""
    with transaction.atomic():
        row = Migration.objects.select_for_update().get(pk=migration.pk)
        cursor = row.discovery_cursor or initial_cursor()
        stalls = int(cursor.get("stalls") or 0) + 1
        if stalls >= MAX_STALLS:
            row.status = Migration.Status.FAILED
            row.failure = f"Discovery kept stopping on {site_label(row.scope)}: {why}."
            row.discovery_cursor = None
            row.save(
                update_fields=["status", "failure", "discovery_cursor", "updated_at"],
            )
            migration.status = row.status
            return True
        cursor["stalls"] = stalls
        row.discovery_cursor = cursor
        row.save(update_fields=["discovery_cursor", "updated_at"])
    return False


def _clear_stalls(migration: Migration) -> None:
    with transaction.atomic():
        row = Migration.objects.select_for_update().get(pk=migration.pk)
        if row.discovery_cursor and row.discovery_cursor.pop("stalls", None):
            row.save(update_fields=["discovery_cursor", "updated_at"])


def fail(migration: Migration, exc: SiteUnreadableError) -> None:
    migration.status = Migration.Status.FAILED
    migration.failure = f"Couldn't read {site_label(migration.scope)}: {exc.reason}."
    migration.discovery_cursor = None
    migration.save(
        update_fields=["status", "failure", "discovery_cursor", "updated_at"],
    )


def _feedless_pipeline(migration: Migration) -> None:
    """A site with no feed still needs a map, and the map lives on a pipeline: one off,
    with no feed address, which can't be turned on until it has one."""
    with transaction.atomic():
        row = Migration.objects.select_for_update().get(pk=migration.pk)
        if row.pipeline_id is None:
            row.pipeline = FeedPipeline.objects.create(
                chain_id=row.chain_id,
                wallet_address=row.wallet_address,
                publication_seed_uid=row.publication_seed_uid,
                feed_url="",
                enabled=False,
                on_item_change=new_feed_on_change(),
            )
            row.save(update_fields=["pipeline", "updated_at"])
        migration.pipeline = row.pipeline


def finish(migration: Migration) -> bool:
    """Move a finished discovery to inspecting; False if sources restarted it."""
    if migration.pipeline_id is None:
        _feedless_pipeline(migration)
    moved = Migration.objects.filter(
        pk=migration.pk,
        status=Migration.Status.DISCOVERING,
        discovery_cursor__isnull=True,
    ).update(status=Migration.Status.INSPECTING, updated_at=timezone.now())
    if moved:
        migration.status = Migration.Status.INSPECTING
    return bool(moved)
