"""The link-back check: the site links to the author's PermaPress page.

The check reads the scope's home page, its About page, any nav link named About and the
five newest posts in the site's feed: every item's content in the feed first, then the
posts' own pages. A link to PermaPress counts when it reaches the wallet's identity, or
the Re-publish's publication: a ``/@handle`` through the handles table, any other page
through the ``permapress:seed-uid`` meta its head carries and the chain. The phrase
issued at create counts on the same pages while unexpired. A check after a pass reads
the page the link was found on before the others. A pass covers the scope only.

``check_site`` is the check on plain values. An Auto-publish feed runs it too
(permapress 0345, feed_links.py), with its own newest items as the recent posts.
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
    # What passed: the phrase and not a link, and whether it was in a post.
    by_phrase: bool = False
    in_post: bool = False
    # A PermaPress page the site links to that couldn't be opened, so a miss may be
    # ours. A Re-publish doesn't read this.
    unread_link: str = ""


@dataclass(frozen=True)
class LinkSubject:
    """Whose link the check looks for, and where."""

    wallet: str
    publication: str
    scope: str
    # Blank when there is none, or it no longer counts.
    phrase: str = ""
    # The page the link was last found on: read first.
    found_on: str = ""
    # An author's own page on a site with many writers.
    own_page: str = ""
    # The recent posts, as feed items. None: the site's own feed is found and read.
    posts: list[dict[str, Any]] | None = None


def new_phrase() -> str:
    raw = base64.b32encode(secrets.token_bytes(8)).decode().lower()
    return PHRASE_PREFIX + raw[:12]


def issue_phrase(migration: Migration, now: datetime) -> str:
    phrase = new_phrase()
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
    def __init__(self, subject: LinkSubject, fetcher: Fetcher) -> None:
        self.s = subject
        self.fetcher = fetcher
        self.wallet = subject.wallet.lower()
        self.publication = subject.publication.lower()
        self.phrase = subject.phrase.lower()
        self.by_phrase = False
        self.unread_link = ""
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
        return got.ok and in_scope(got.final_url, self.s.scope)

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
        if not got.ok and got.status not in NOT_RETRIED:
            self.unread_link = self.unread_link or url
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

    def has_phrase(self, html: str) -> bool:
        found = bool(self.phrase) and self.phrase in author_text(html).lower()
        self.by_phrase = self.by_phrase or found
        return found

    # --- recent posts --------------------------------------------------------------

    def posts_feed(self, root_html: str) -> str | None:
        """The site's first feed in scope that isn't its comments feed."""
        scope_path = urlsplit(self.s.scope).path
        for url in feed_links(root_html, self.s.scope):
            if not in_scope(url, self.s.scope):
                continue
            parts = urlsplit(url)
            own = f"{parts.path.removeprefix(scope_path)}?{parts.query}"
            if not _COMMENTS_FEED_RE.search(own):
                return url
        return None

    def recent_posts(self, root_html: str) -> list[tuple[str, dict[str, Any]]]:
        """The feed's newest items whose post is in scope, as (its address, item)."""
        items = self.s.posts
        if items is None:
            items = self.site_feed_items(root_html)
        posts = [(str(item.get("link") or ""), item) for item in items[:FEED_ITEMS]]
        return [(url, item) for url, item in posts if in_scope(url, self.s.scope)]

    def site_feed_items(self, root_html: str) -> list[dict[str, Any]]:
        feed = self.posts_feed(root_html)
        if feed is None:
            return []
        got = self.read(feed)
        if not got.ok:
            return []
        try:
            return ingest_client.parse_feed_xml(got.body)
        except Exception:  # noqa: BLE001 -- a feed we can't parse has no posts
            return []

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
        scope = self.s.scope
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
        own = self.s.own_page
        if own and own not in {u for u, _ in read} and in_scope(own, scope):
            got = self.read(own)
            if self.readable(got):
                read.append((own, got.body))
        return read

    def passed(self, url: str, *, in_post: bool = False) -> LinkCheck:
        return LinkCheck(
            passed=True,
            page_url=url,
            pages=self.pages,
            by_phrase=self.by_phrase,
            in_post=in_post,
        )

    def missed(self, reason: str, *, failed: bool = False) -> LinkCheck:
        return LinkCheck(
            passed=False,
            pages=self.pages,
            reason=reason,
            failed=failed,
            unread_link=self.unread_link,
        )

    def run(self) -> LinkCheck:
        """The page the link was last found on, then the rest of the site.

        Reading that page first keeps a post counting after it leaves the feed's newest
        items, and makes the usual check at approval two reads.
        """
        site = site_label(self.s.scope)
        before = self.s.found_on
        if not before or not in_scope(before, self.s.scope):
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
        root = self.read(self.s.scope)
        if not root.ok:
            return self.missed(
                robots_reason(site, self.s.scope)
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
                return self.passed(url, in_post=True)
        try:
            found = self.post_page_that_counts([url for url, _item in posts])
        except OverBudgetError:
            # Out of time with only post pages left. That is a miss when the page the
            # link was on no longer has it; otherwise nobody can say yet.
            if not link_gone:
                raise
            found = None
        if found:
            return self.passed(found, in_post=True)
        return self.missed(f"No link to your PermaPress page was found on {site}.")


def check_site(subject: LinkSubject, fetcher: Fetcher) -> LinkCheck:
    """Raises ``ChainUnavailableError`` when the chain can't be read: never a pass."""
    return _Check(subject, fetcher).run()


def _live_phrase(migration: Migration) -> str:
    expires = migration.linkback_phrase_expires_at
    if expires is None or expires <= timezone.now():
        return ""
    return migration.linkback_phrase


def check_link(migration: Migration, fetcher: Fetcher) -> LinkCheck:
    """A Re-publish's check. Raises ``ChainUnavailableError`` as ``check_site`` does."""
    subject = LinkSubject(
        wallet=migration.wallet_address,
        publication=migration.publication_seed_uid,
        scope=migration.scope,
        phrase=_live_phrase(migration),
        found_on=migration.verified_by_url,
    )
    return check_site(subject, fetcher)


UNFINISHED = "The check couldn't finish. Try again."


def why_unfinished(exc: Exception, site: str) -> str | None:
    """What stopped a check, for the author. None: nothing we expect, so log it."""
    if isinstance(exc, ChainUnavailableError):
        return "Couldn't read the chain to check the link. Try again."
    if isinstance(exc, HostBusyError):
        return f"{site} asked us to wait. Try again in a few minutes."
    if isinstance(exc, ingest_client.FetchRefusedError):
        return f"Couldn't read {site}: {exc.reason}"
    if isinstance(exc, SoftTimeLimitExceeded):
        return f"{site} took too long to answer. Try again."
    return None


def run_check(migration_id: int) -> None:
    """The body of ``check_migration_link``."""
    migration = Migration.objects.on_this_chain().filter(pk=migration_id).first()
    if migration is None or migration.status != Migration.Status.VERIFYING:
        return
    site = site_label(migration.scope)
    now = timezone.now()
    try:
        result = check_link(migration, Fetcher())
    except Exception as exc:
        reason = why_unfinished(exc, site)
        if reason is None:
            logger.exception("Re-publish %s: link-back check stopped", migration.pk)
            reason = UNFINISHED
        result = LinkCheck(passed=False, reason=reason, failed=True)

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
