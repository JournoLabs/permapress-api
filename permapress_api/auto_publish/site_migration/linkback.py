"""The link-back check: the site links to the author's PermaPress page.

The check reads the scope's home page, its About page and any nav link named About. A
link to PermaPress counts when it reaches the wallet's identity, or the Re-publish's
publication: a ``/@handle`` through the handles table, any other page through the
``permapress:seed-uid`` meta its head carries and the chain. Failing that, the phrase
issued at create counts while unexpired, on those pages or in one of the five newest
items of the site's feed. A pass covers the scope only.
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
from urllib.parse import urlsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.utils import timezone

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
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
        self.followed: set[str] = set()
        self.hosts = _site_hosts()

    def read(self, url: str) -> Fetched:
        self.pages.append(url)
        return self.fetcher.get(url)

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

    def feed_page_with_phrase(self, root_html: str, phrase: str) -> str | None:
        feeds = [
            u for u in feed_links(root_html, self.m.scope) if in_scope(u, self.m.scope)
        ]
        if not feeds:
            return None
        got = self.read(feeds[0])
        if not got.ok:
            return None
        try:
            items = ingest_client.parse_feed_xml(got.body)
        except Exception:  # noqa: BLE001 -- a feed we can't parse has no phrase
            return None
        for item in items[:FEED_ITEMS]:
            link = str(item.get("link") or "")
            content = " ".join(
                str(item.get(k) or "")
                for k in ("content:encoded", "content", "contentSnippet", "summary")
            )
            if phrase in author_text(content).lower() and in_scope(link, self.m.scope):
                return link
            if link and in_scope(link, self.m.scope):
                page = self.read(link)
                if self.readable(page) and phrase in author_text(page.body).lower():
                    return link
        return None

    # --- the check -------------------------------------------------------------------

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

    def phrase_on(self, read: list[tuple[str, str]]) -> str | None:
        phrase = self.phrase()
        if not phrase:
            return None
        for url, body in read:
            if phrase in author_text(body).lower():
                return url
        if read and read[0][0] == self.m.scope:
            return self.feed_page_with_phrase(read[0][1], phrase)
        return None

    def run(self) -> LinkCheck:
        site = site_label(self.m.scope)
        root = self.read(self.m.scope)
        if not root.ok:
            status = f" ({root.status})" if root.status else ""
            return LinkCheck(
                passed=False,
                pages=self.pages,
                reason=f"Couldn't read {site}{status}.",
                failed=True,
            )
        read = self.pages_to_read(root)
        for url, body in read:
            if self.links_back(body, url):
                return LinkCheck(passed=True, page_url=url, pages=self.pages)
        by_phrase = self.phrase_on(read)
        if by_phrase:
            return LinkCheck(passed=True, page_url=by_phrase, pages=self.pages)
        return LinkCheck(
            passed=False,
            pages=self.pages,
            reason=f"No link to your PermaPress page was found on {site}.",
        )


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
