"""The link-back check: the site links to the author's PermaPress page.

The check reads the scope's home page, its About page, any nav link named About and the
five newest posts in the site's feed: every item's content in the feed first, then the
posts' own pages. A link to PermaPress counts when it reaches the wallet's identity, or
the Re-publish's publication: a ``/@handle`` through the handles table, any other page
through the ``permapress:seed-uid`` meta its head carries and the chain. The phrase
issued at create counts on the same pages while unexpired. A check after a pass reads
the page the link was found on before the others. A pass covers the scope only.
"""

from __future__ import annotations

import base64
import logging
import re
import secrets
from dataclasses import dataclass
from dataclasses import field
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.utils import timezone

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.site_migration.fetching import NOT_RETRIED
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.fetching import robots_reason
from permapress_api.auto_publish.site_migration.html import author_links
from permapress_api.auto_publish.site_migration.html import author_text
from permapress_api.auto_publish.site_migration.html import feed_links
from permapress_api.auto_publish.site_migration.html import links
from permapress_api.auto_publish.site_migration.html import meta_content
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import site_label
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.handles.chain import TargetRefusedError
from permapress_api.handles.chain import check_target
from permapress_api.handles.models import Handle

if TYPE_CHECKING:
    from permapress_api.auto_publish.site_migration.fetching import Fetched

logger = logging.getLogger(__name__)

PHRASE_DAYS = 7
PHRASE_PREFIX = "permapress-"
MAX_PERMAPRESS_LINKS = 10
FEED_ITEMS = 5
SEED_UID_META = "permapress:seed-uid"

_SEED_UID_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")
_HANDLE_PATH_RE = re.compile(r"^/@([A-Za-z0-9_-]+)/?$")
_COMMENTS_FEED_RE = re.compile(r"\bcomments\b", re.IGNORECASE)
# A feed item's HTML. ``contentSnippet`` is left out for links: it is the content's
# text, where quoted markup reads as markup and the comment wrappers are gone.
_ITEM_HTML = ("content:encoded", "content", "summary")
_ITEM_TEXT = (*_ITEM_HTML, "contentSnippet")


@dataclass
class LinkCheck:
    passed: bool
    page_url: str = ""
    pages: list[str] = field(default_factory=list)
    reason: str = ""
    # The site couldn't be read, as opposed to read without a link.
    failed: bool = False


def issue_phrase(migration: Migration, now: datetime) -> str:
    raw = base64.b32encode(secrets.token_bytes(8)).decode().lower()
    phrase = PHRASE_PREFIX + raw[:12]
    migration.linkback_phrase = phrase
    migration.linkback_phrase_expires_at = now + timedelta(days=PHRASE_DAYS)
    return phrase


def seed_uid_from_page(html: str) -> str | None:
    # Only the page's head: a post or comment could carry the meta in its body.
    content = meta_content(html, SEED_UID_META, head_only=True)
    if content and _SEED_UID_RE.match(content):
        return content.lower()
    return None


def _site_hosts() -> set[str]:
    return {str(h).strip().lower() for h in settings.PERMAPRESS_SITE_HOSTS if h}


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


class _Check:
    def __init__(self, migration: Migration, fetcher: Fetcher) -> None:
        self.m = migration
        self.fetcher = fetcher
        self.wallet = migration.wallet_address.lower()
        self.publication = migration.publication_seed_uid.lower()
        self.pages: list[str] = []
        self.got: dict[str, Fetched] = {}
        self.followed: set[str] = set()
        self.hosts = _site_hosts()

    def read(self, url: str) -> Fetched:
        """A page of the site, fetched once however many places name it."""
        url = url.split("#", 1)[0]
        if url not in self.got:
            self.pages.append(url)
            self.got[url] = self.fetcher.get(url)
        return self.got[url]

    def readable(self, got: Fetched) -> bool:
        return got.ok and in_scope(got.final_url, self.m.scope)

    # --- links to PermaPress ------------------------------------------------------

    def handle_counts(self, name: str) -> bool:
        handle = Handle.objects.filter(
            handle=name.lower(),
            chain_id=current_chain_id(),
            retired_at__isnull=True,
            wallet_address=self.wallet,
        ).first()
        if handle is None:
            return False
        return (
            handle.schema == "identity" or handle.seed_uid.lower() == self.publication
        )

    def page_counts(self, url: str) -> bool:
        got = self.fetcher.get(url)
        if not got.ok or _host(got.final_url) not in self.hosts:
            return False
        uid = seed_uid_from_page(got.body)
        if uid is None:
            return False
        try:
            target = check_target(self.wallet, uid)
        except TargetRefusedError:
            return False
        return target.schema == "identity" or uid == self.publication

    def links_back(self, html: str, base: str) -> bool:
        for href, _text in author_links(html, base):
            if _host(href) not in self.hosts:
                continue
            path = urlsplit(href).path or "/"
            match = _HANDLE_PATH_RE.match(path)
            if match:
                if self.handle_counts(match.group(1)):
                    return True
                continue
            key = href.split("#", 1)[0]
            if key in self.followed or len(self.followed) >= MAX_PERMAPRESS_LINKS:
                continue
            self.followed.add(key)
            if self.page_counts(key):
                return True
        return False

    # --- the phrase ----------------------------------------------------------------

    def phrase(self) -> str | None:
        expires = self.m.linkback_phrase_expires_at
        if not self.m.linkback_phrase or expires is None or expires <= timezone.now():
            return None
        return self.m.linkback_phrase.lower()

    def has_phrase(self, html: str) -> bool:
        phrase = self.phrase()
        return phrase is not None and phrase in author_text(html).lower()

    # --- recent posts --------------------------------------------------------------

    def posts_feed(self, root_html: str) -> str | None:
        """The site's first feed in scope that isn't its comments feed."""
        scope_path = urlsplit(self.m.scope).path
        for url in feed_links(root_html, self.m.scope):
            if not in_scope(url, self.m.scope):
                continue
            parts = urlsplit(url)
            own = f"{parts.path.removeprefix(scope_path)}?{parts.query}"
            if not _COMMENTS_FEED_RE.search(own):
                return url
        return None

    def recent_posts(self, root_html: str) -> list[tuple[str, dict[str, Any]]]:
        """The feed's newest items whose post is in scope, as (its address, item)."""
        feed = self.posts_feed(root_html)
        if feed is None:
            return []
        got = self.read(feed)
        if not got.ok:
            return []
        try:
            items = ingest_client.parse_feed_xml(got.body)
        except Exception:  # noqa: BLE001 -- a feed we can't parse has no posts
            return []
        posts = [(str(item.get("link") or ""), item) for item in items[:FEED_ITEMS]]
        return [(url, item) for url, item in posts if in_scope(url, self.m.scope)]

    def item_counts(self, url: str, item: dict[str, Any]) -> bool:
        if any(self.links_back(str(item.get(k) or ""), url) for k in _ITEM_HTML):
            return True
        return self.has_phrase(" ".join(str(item.get(k) or "") for k in _ITEM_TEXT))

    def post_page_that_counts(self, urls: list[str]) -> str | None:
        for url in urls:
            page = self.read(url)
            if self.readable(page) and self.counts(page.body, url):
                return url
        return None

    # --- the check -------------------------------------------------------------------

    def counts(self, html: str, base: str) -> bool:
        return self.links_back(html, base) or self.has_phrase(html)

    def pages_to_read(self, root: Fetched) -> list[tuple[str, str]]:
        """The root, the first About spelling that answers, nav links named About."""
        scope = self.m.scope
        read: list[tuple[str, str]] = []
        if self.readable(root):
            read.append((scope, root.body))
        for about in (f"{scope}about", f"{scope}about/"):
            got = self.read(about)
            if got.ok:
                if self.readable(got):
                    read.append((about, got.body))
                break
        seen = {u for u, _ in read} | set(self.pages)
        for raw, text in links(root.body, root.final_url):
            href = raw.split("#", 1)[0]
            named_about = text.strip().lower() == "about"
            if not named_about or href in seen or not in_scope(href, scope):
                continue
            seen.add(href)
            got = self.read(href)
            if self.readable(got):
                read.append((href, got.body))
        return read

    def passed(self, url: str) -> LinkCheck:
        return LinkCheck(passed=True, page_url=url, pages=self.pages)

    def missed(self, reason: str, *, failed: bool = False) -> LinkCheck:
        return LinkCheck(passed=False, pages=self.pages, reason=reason, failed=failed)

    def run(self) -> LinkCheck:
        """The page the link was last found on, then the rest of the site.

        Reading that page first keeps a post counting after it leaves the feed's newest
        items, and makes the usual check at approval two reads.
        """
        site = site_label(self.m.scope)
        before = self.m.verified_by_url
        if not before or not in_scope(before, self.m.scope):
            return self.search(site)
        got = self.read(before)
        if self.readable(got) and self.counts(got.body, before):
            return self.passed(before)
        was_read = got.ok or got.status in NOT_RETRIED
        result = self.search(site, link_gone=was_read)
        if result.passed or was_read:
            return result
        return self.missed(
            robots_reason(site, before)
            if got.refused_by_robots
            else f"Couldn't read {before}.",
            failed=True,
        )

    def search(self, site: str, *, link_gone: bool = False) -> LinkCheck:
        """``link_gone``: the page the link was on was read, and it isn't there now."""
        root = self.read(self.m.scope)
        if not root.ok:
            return self.missed(
                robots_reason(site, self.m.scope)
                if root.refused_by_robots
                else f"Couldn't read {site} ({root.status}).",
                failed=True,
            )
        read = self.pages_to_read(root)
        for url, body in read:
            if self.counts(body, url):
                return self.passed(url)
        posts = self.recent_posts(root.body) if self.readable(root) else []
        for url, item in posts:
            if self.item_counts(url, item):
                return self.passed(url)
        try:
            found = self.post_page_that_counts([url for url, _item in posts])
        except OverBudgetError:
            # Out of time with only post pages left. That is a miss when the page the
            # link was on no longer has it; otherwise nobody can say yet.
            if not link_gone:
                raise
            found = None
        if found:
            return self.passed(found)
        return self.missed(f"No link to your PermaPress page was found on {site}.")


def check_link(migration: Migration, fetcher: Fetcher) -> LinkCheck:
    """Raises ``ChainUnavailableError`` when the chain can't be read: never a pass."""
    return _Check(migration, fetcher).run()


def run_check(migration_id: int) -> None:
    """The body of ``check_migration_link``."""
    migration = Migration.objects.on_this_chain().filter(pk=migration_id).first()
    if migration is None or migration.status != Migration.Status.VERIFYING:
        return
    site = site_label(migration.scope)
    now = timezone.now()
    try:
        result = check_link(migration, Fetcher())
    except ChainUnavailableError:
        result = LinkCheck(
            passed=False,
            reason="Couldn't read the chain to check the link. Try again.",
            failed=True,
        )
    except HostBusyError:
        result = LinkCheck(
            passed=False,
            reason=f"{site} asked us to wait. Try again in a few minutes.",
            failed=True,
        )
    except ingest_client.FetchRefusedError as exc:
        result = LinkCheck(
            passed=False,
            reason=f"Couldn't read {site}: {exc.reason}",
            failed=True,
        )
    except SoftTimeLimitExceeded:
        result = LinkCheck(
            passed=False,
            reason=f"{site} took too long to answer. Try again.",
            failed=True,
        )
    except Exception:
        logger.exception("Re-publish %s: link-back check stopped", migration.pk)
        result = LinkCheck(
            passed=False,
            reason="The check couldn't finish. Try again.",
            failed=True,
        )

    migration.linkback_checked_at = now
    migration.linkback_pages = result.pages
    if result.passed:
        migration.linkback_state = Migration.LinkbackState.PASSED
        migration.linkback_error = ""
        migration.verified_at = now
        migration.verified_by_url = result.page_url
        migration.save()
        from permapress_api.auto_publish.site_migration.discovery import start_discovery  # noqa: PLC0415

        start_discovery(migration)
        return
    migration.linkback_state = (
        Migration.LinkbackState.FAILED
        if result.failed
        else Migration.LinkbackState.NOT_FOUND
    )
    migration.linkback_error = result.reason
    migration.save()
