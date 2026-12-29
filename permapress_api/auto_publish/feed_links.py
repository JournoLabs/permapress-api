"""An Auto-publish feed's link back (permapress 0345).

A feed turns on, and publishes each item, only while its site links to the owner's
PermaPress page. The check is Re-publish's (``linkback.check_site``) with a feed's own
site, recent posts and phrase. ``FeedLink`` keeps the last answer, one row for each
wallet, publication and feed.

Turn on checks inside its request. An item checks when the last pass is over 24 hours
old: ``admit`` puts the run back to ``detected`` and queues ``run_check``, which reads
the site once for every item waiting and sends each on. So a slow site holds up only
its own feed, and a run whose worker dies is mapped again by the sweep, which asks
again. The sweep also paces the retries of a site that can't be read: its items wait in
``detected`` for an hour before they are Held (permapress 0347).

A changed item (permapress 0269) follows the same ``verdict``. Its update waits in
``checking``, and ``item_updates.admit_update`` does what ``admit`` does for a run.
"""

from __future__ import annotations

import hashlib
import logging
import re
from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from django.core.cache import cache
from django.utils import timezone

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.linkback import PHRASE_DAYS
from permapress_api.auto_publish.site_migration.linkback import UNFINISHED
from permapress_api.auto_publish.site_migration.linkback import LinkCheck
from permapress_api.auto_publish.site_migration.linkback import LinkSubject
from permapress_api.auto_publish.site_migration.linkback import check_site
from permapress_api.auto_publish.site_migration.linkback import new_phrase
from permapress_api.auto_publish.site_migration.linkback import why_unfinished
from permapress_api.auto_publish.site_migration.urls import ScopeRefusedError
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import scope_for
from permapress_api.auto_publish.site_migration.urls import site_label
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.features import feature_on
from permapress_api.features import feature_served

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from permapress_api.auto_publish.ingest_client import ParsedFeed
    from permapress_api.auto_publish.run_claims import Claim

logger = logging.getLogger(__name__)

FLAG = "feed-link-back"

# How long a pass lets items publish before the site is read again.
PASS_GOOD_FOR = timedelta(hours=24)
# How long items go on publishing after the last pass while the site can't be read.
UNREADABLE_FOR = timedelta(days=7)
# How long an item waits while its site is read again, before it is Held.
RETRY_UNREAD_FOR = timedelta(hours=1)
# A failure this long after the check before it starts a new outage. Well past the time
# between two retries (run_claims.window_start, 7 minutes).
NEW_OUTAGE_AFTER = timedelta(minutes=30)
# How long a feed that was on before the rule goes on without the link.
NOTICE = timedelta(days=30)
# A Check still running after this died: another may start.
CHECK_GIVEN_UP = timedelta(minutes=3)
# Past the task's hard limit, so the lock outlives any check that holds it.
LOCK_S = 150
# How long one queued check stands for every item that arrives before it starts.
QUEUED_S = 300

PAGE_UNREAD = "Couldn't open your PermaPress page to check the link. Try again."
FEED_UNREAD = "Couldn't read the feed: {why}."

State = FeedLink.State

_INDEX_FILE_RE = re.compile(r"/[^/]+\.(?:html?|php|aspx?)/?$", re.IGNORECASE)
_FEED_SEGMENTS = {"feed", "rss", "atom"}


class FeedUnreadError(Exception):
    def __init__(self, why: str) -> None:
        super().__init__(why)
        self.why = why


# --- whose site it is -----------------------------------------------------------------


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return urlunsplit((parts.scheme, parts.netloc, "/", "", ""))


def site_of(feed_url: str, channel_link: str) -> str:
    """The site a feed says it belongs to, as a scope, or its host's root."""
    given = channel_link.strip()
    # Neither a whole address nor a path (``mag.test/blog``) names no site.
    if "://" in given or given.startswith("/"):
        try:
            parts = urlsplit(urljoin(feed_url, given))
            path = _INDEX_FILE_RE.sub("/", parts.path)
            return scope_for(urlunsplit((parts.scheme, parts.netloc, path, "", "")))
        except ValueError:
            # ScopeRefusedError is one: an address that isn't a site's.
            pass
    return scope_for(_origin(feed_url))


def own_page_of(feed_url: str, site: str) -> str:
    """The page an author's own feed sits under (``/author/ana/`` for
    ``/author/ana/feed``), or "" when it sits under the site itself."""
    parts = urlsplit(feed_url)
    segments = [s for s in parts.path.split("/") if s][:-1]
    while segments and segments[-1].lower() in _FEED_SEGMENTS:
        segments.pop()
    if not segments:
        return ""
    page = urlunsplit((parts.scheme, parts.netloc, f"/{'/'.join(segments)}/", "", ""))
    below = in_scope(page, site) and urlsplit(page).path != urlsplit(site).path
    return page if below else ""


def one_author_on_every_item(names_by_item: list[list[str]] | None) -> bool:
    """Whether some name is on every item: Ana's own feed, guests or not. A feed of
    several writers' posts has none."""
    if not names_by_item:
        return False
    return bool(
        set.intersection(*({author_key(n) for n in names} for names in names_by_item)),
    )


def label(link: FeedLink) -> str:
    """The site as the owner reads it: host and path."""
    try:
        return site_label(link.site or site_of(link.feed_url, ""))
    except ScopeRefusedError:
        return link.feed_url


# --- the row --------------------------------------------------------------------------


def _named(wallet: str, publication: str, feed_url: str) -> dict[str, Any]:
    """The fields that name one row."""
    return {
        "chain_id": current_chain_id(),
        "wallet_address": wallet.lower(),
        "publication_seed_uid": publication.strip().lower(),
        "feed_key": hashlib.sha256(feed_url.strip().encode()).hexdigest(),
    }


def link_for(wallet: str, publication: str, feed_url: str) -> FeedLink:
    link, _made = FeedLink.objects.get_or_create(
        **_named(wallet, publication, feed_url),
        defaults={"feed_url": feed_url.strip()},
    )
    return link


def link_for_pipeline(pipeline: FeedPipeline) -> FeedLink:
    return link_for(
        pipeline.wallet_address,
        pipeline.publication_seed_uid,
        pipeline.feed_url,
    )


def show_phrase(link: FeedLink, now: datetime) -> None:
    """Give the owner a phrase to use: the one they have, or a new one once it has
    expired unfound."""
    if link.phrase and _live_phrase(link, now):
        return
    FeedLink.objects.filter(pk=link.pk, phrase=link.phrase).update(
        phrase=new_phrase(),
        phrase_expires_at=now + timedelta(days=PHRASE_DAYS),
        phrase_found_at=None,
    )
    link.refresh_from_db()


def _live_phrase(link: FeedLink, now: datetime) -> str:
    if link.phrase_found_at is not None:
        return link.phrase
    expires = link.phrase_expires_at
    return link.phrase if expires is not None and expires > now else ""


def checking(link: FeedLink, now: datetime) -> bool:
    started = link.check_started_at
    if started is None or started < now - CHECK_GIVEN_UP:
        return False
    return link.checked_at is None or link.checked_at < started


# --- the check ------------------------------------------------------------------------


def read_feed(link: FeedLink, fetcher: Fetcher) -> ParsedFeed:
    """Read the feed, and set whose site it is and how many people write in it."""
    url = link.feed_url
    try:
        xml, final_url = fetcher.within_budget(
            url,
            lambda t: ingest_client.fetch_feed(url, timeout=t),
        )
        feed = fetcher.within_budget(
            url,
            lambda t: ingest_client.parse_feed(xml, timeout=t),
        )
    except OverBudgetError:
        raise
    except Exception as exc:
        raise FeedUnreadError(ingest_client.why_unreadable(exc)) from exc
    # The address the feed came from: one that only redirects to someone else's feed
    # can't make its own host the site.
    site = site_of(final_url, feed.link)
    if link.site and not (in_scope(site, link.site) and in_scope(link.site, site)):
        link.state = State.NOT_CHECKED
        link.passed_at = None
        link.found_on = ""
        link.found_in_post = False
        link.missing_since = None
        link.phrase = ""
        link.phrase_expires_at = None
        link.phrase_found_at = None
    link.site = site
    # Only from where the feed is served, and never with a query: ``?author_name=ana``
    # on Bob's feed can serve Ana's posts, and an address under Bob's page can redirect
    # to everyone's.
    queried = urlsplit(url).query or urlsplit(final_url).query
    link.names_many = len({author_key(name) for name in feed.authors}) > 1
    # A page above several writers' posts, such as a blog's index, is nobody's own
    # (permapress 0351).
    shared = link.names_many and not one_author_on_every_item(feed.names_by_item)
    before = link.own_page
    link.own_page = "" if queried or shared else own_page_of(final_url, site)
    if before and link.own_page != before and link.found_on == before:
        # Or the check would go on finding the link where it no longer counts.
        link.found_on = ""
    return feed


# Never hold_emailed_at or check_started_at outside a pass: others claim those.
_CHECK_FIELDS = (
    "site",
    "own_page",
    "names_many",
    "state",
    "checked_at",
    "pages",
    "error",
    "passed_at",
    "found_on",
    "found_in_post",
    "missing_since",
    "unread_since",
)
_PHRASE_FIELDS = ("phrase", "phrase_expires_at", "phrase_found_at")


def check(link: FeedLink, fetcher: Fetcher) -> LinkCheck:
    """Check the site now and save the answer.

    Raises ``ChainUnavailableError`` when the chain can't be read, which says nothing
    about the site: the last answer stands.
    """
    phrase, passed_at = link.phrase, link.passed_at
    checked_at, unread_since = link.checked_at, link.unread_since
    try:
        result = _look(link, fetcher)
    except ChainUnavailableError as exc:
        link.error = why_unfinished(exc, label(link)) or UNFINISHED
        link.checked_at = timezone.now()
        _save(link, ["error", "checked_at"], unless_passed_since=passed_at)
        raise
    except Exception as exc:  # noqa: BLE001 -- _why logs what it doesn't expect
        result = LinkCheck(passed=False, reason=_why(exc, link), failed=True)
    fields = list(_CHECK_FIELDS)
    now = timezone.now()
    link.checked_at = now
    link.pages = result.pages
    link.error = "" if result.passed else result.reason
    link.unread_since = None
    if result.passed:
        # The page it was on before passes without saying again that it is a post.
        same = result.page_url == link.found_on
        link.found_in_post = result.in_post or (same and link.found_in_post)
        link.state = State.PASSED
        link.passed_at = now
        link.found_on = result.page_url
        link.missing_since = None
        link.hold_emailed_at = None
        fields.append("hold_emailed_at")
        if result.by_phrase and link.phrase_found_at is None:
            link.phrase_found_at = now
            fields.append("phrase_found_at")
    elif result.failed:
        link.state = State.FAILED
        same_outage = checked_at is not None and checked_at >= now - NEW_OUTAGE_AFTER
        link.unread_since = (unread_since if same_outage else None) or now
    else:
        link.state = State.NOT_FOUND
        link.missing_since = link.missing_since or now
    if link.phrase != phrase:
        # The site changed. Otherwise the owner's page may have renewed it meanwhile.
        fields += [f for f in _PHRASE_FIELDS if f not in fields]
    if result.passed:
        link.save(update_fields=fields)
    else:
        _save(link, fields, unless_passed_since=passed_at)
    return result


def _save(
    link: FeedLink,
    fields: list[str],
    *,
    unless_passed_since: datetime | None,
) -> None:
    """Save a check that found no link, unless another passed while it ran: Turn on
    checks without the lock, and a slower check must not undo its pass."""
    values = {name: getattr(link, name) for name in fields}
    row = FeedLink.objects.filter(pk=link.pk, passed_at=unless_passed_since)
    if not row.update(**values):
        link.refresh_from_db()


def _look(link: FeedLink, fetcher: Fetcher) -> LinkCheck:
    feed = read_feed(link, fetcher)
    # On a site with many writers, one contributor's post says nothing about the rest.
    was_a_post = link.found_in_post and link.names_many
    result = check_site(
        LinkSubject(
            wallet=link.wallet_address,
            publication=link.publication_seed_uid,
            scope=link.site,
            phrase=_live_phrase(link, timezone.now()),
            found_on="" if was_a_post else link.found_on,
            own_page=link.own_page,
            posts=[] if link.names_many else feed.items,
        ),
        fetcher,
    )
    if not result.passed and not result.failed and result.unread_link:
        result.failed = True
        result.reason = PAGE_UNREAD
    return result


def _why(exc: Exception, link: FeedLink) -> str:
    if isinstance(exc, FeedUnreadError):
        return FEED_UNREAD.format(why=exc.why)
    if isinstance(exc, OverBudgetError):
        return f"{label(link)} took too long to answer. Try again."
    reason = why_unfinished(exc, label(link))
    if reason is None:
        logger.exception("Feed link %s: the check stopped", link.pk)
    return reason or UNFINISHED


# --- each item ------------------------------------------------------------------------


def gated(pipeline: FeedPipeline, now: datetime) -> bool:
    """Whether the feed's items need the link now."""
    required_from = pipeline.link_required_from
    return (
        required_from is not None
        and required_from <= now
        and feature_on(FLAG, pipeline.wallet_address)
    )


def needs_check(link: FeedLink, now: datetime) -> bool:
    """A link known to be gone is looked for again, however recent the last pass."""
    return (
        link.passed_at is None
        or link.missing_since is not None
        or link.passed_at < now - PASS_GOOD_FOR
    )


def hold_sentence(link: FeedLink, now: datetime) -> str:
    """Why the last check holds an item, or "" when it doesn't."""
    if link.state == State.PASSED:
        return ""
    if link.state == State.NOT_FOUND:
        verb = "no longer links" if link.passed_at else "doesn't link"
        return f"{label(link)} {verb} to your PermaPress page."
    recent = link.passed_at is not None and link.passed_at >= now - UNREADABLE_FOR
    if recent and link.missing_since is None:
        return ""
    return f"Couldn't read {label(link)} to check its link."


class Answer(Enum):
    PUBLISH = "publish"
    # Wait for the site to be read: ``ask_for_check``.
    CHECK = "check"
    # Leave it to the sweep, which has a site that can't be read read again.
    LATER = "later"
    HOLD = "hold"


@dataclass(frozen=True)
class Verdict:
    answer: Answer
    link: FeedLink | None = None
    # What the item says while it waits for a later read, or once it is Held.
    sentence: str = ""


def verdict(pipeline: FeedPipeline, now: datetime, *, checked: bool) -> Verdict:
    """What the feed's link says about an item about to publish, new or changed. Reads
    only the row. ``checked``: a check has finished since the item began to wait."""
    if not gated(pipeline, now):
        return Verdict(Answer.PUBLISH)
    link = link_for_pipeline(pipeline)
    if not needs_check(link, now):
        return Verdict(Answer.PUBLISH, link)
    if not checked or link.checked_at is None:
        return Verdict(Answer.CHECK, link)
    sentence = hold_sentence(link, now)
    if not sentence:
        return Verdict(Answer.PUBLISH, link)
    if _still_trying(link, now):
        return Verdict(Answer.LATER, link, f"{sentence} Trying again.")
    return Verdict(Answer.HOLD, link, sentence)


def _still_trying(link: FeedLink, now: datetime) -> bool:
    """Whether the site can't be read and the outage is under an hour old."""
    return (
        link.state == State.FAILED
        and link.unread_since is not None
        and link.unread_since > now - RETRY_UNREAD_FOR
    )


def admit(run: FeedItemRun, claim: Claim, *, checked: bool) -> bool:
    """Whether the run may be mapped and published now. If not, it waits for a check or
    is Held. ``checked``: a check has finished since the run began to wait."""
    now = timezone.now()
    said = verdict(run.pipeline, now, checked=checked)
    if said.answer is Answer.PUBLISH:
        return True
    assert said.link is not None
    if said.answer is Answer.HOLD:
        if claim.write(run, status=FeedItemRun.Status.HELD, error=said.sentence):
            email_first_hold(said.link, run.pipeline, now)
        return False
    waiting: dict[str, Any] = {
        "status": FeedItemRun.Status.DETECTED,
        "queued_at": timezone.now(),
    }
    if said.sentence:
        waiting["error"] = said.sentence
    # The check is asked for after the write: one that starts from here on finds this
    # run.
    if claim.write(run, **waiting) and said.answer is Answer.CHECK:
        ask_for_check(said.link)
    return False


def email_first_hold(link: FeedLink, pipeline: FeedPipeline, now: datetime) -> None:
    """One email from the first hold until the next pass, whoever holds the rest."""
    from permapress_api.auto_publish.tasks import send_feed_link_held_email  # noqa: PLC0415

    first = FeedLink.objects.filter(pk=link.pk, hold_emailed_at__isnull=True)
    if first.update(hold_emailed_at=now):
        send_feed_link_held_email.delay(link_id=link.pk, pipeline_id=pipeline.pk)


def _queued_key(link_id: int) -> str:
    return f"feed-link:queued:{link_id}"


def _lock_key(link_id: int) -> str:
    return f"feed-link:checking:{link_id}"


def ask_for_check(link: FeedLink) -> None:
    """Queue a check for whatever waits on this link, unless one is queued already."""
    from permapress_api.auto_publish.tasks import check_feed_link  # noqa: PLC0415

    if cache.add(_queued_key(link.pk), 1, timeout=QUEUED_S):
        check_feed_link.delay(link.pk)


def _pipelines_waiting_on(link: FeedLink, now: datetime) -> QuerySet[FeedPipeline]:
    """The pipelines a check of this link speaks for. One still in its 30 days isn't
    waiting for anything."""
    return FeedPipeline.objects.on_this_chain().filter(
        wallet_address=link.wallet_address,
        publication_seed_uid__iexact=link.publication_seed_uid,
        feed_url=link.feed_url,
        link_required_from__lte=now,
    )


def _waiting(link: FeedLink, now: datetime) -> QuerySet[FeedItemRun]:
    """The runs a check of this link sends on."""
    return FeedItemRun.objects.filter(
        pipeline__in=_pipelines_waiting_on(link, now),
        migration__isnull=True,
        status=FeedItemRun.Status.DETECTED,
    ).order_by("created_at", "pk")


def _waiting_updates(link: FeedLink, now: datetime) -> QuerySet[FeedItemUpdate]:
    """The changed items a check of this link sends on. A Re-publish's post counts: its
    change came from the feed."""
    return FeedItemUpdate.objects.filter(
        run__pipeline__in=_pipelines_waiting_on(link, now),
        status=FeedItemUpdate.Status.CHECKING,
    ).order_by("created_at", "pk")


def _anything_waits(link: FeedLink, now: datetime) -> bool:
    return _waiting(link, now).exists() or _waiting_updates(link, now).exists()


def run_check(link_id: int, *, asked: bool = False) -> bool:
    """The body of ``check_feed_link``: read the site once, then send on every item that
    waits. ``asked``: the owner pressed Check, so read it even if none does.

    False when another check holds the lock: that one sends on whatever this one was
    queued for, unless its worker died, so the task looks again later."""
    from permapress_api.auto_publish.tasks import admit_feed_item_update  # noqa: PLC0415
    from permapress_api.auto_publish.tasks import map_feed_item  # noqa: PLC0415

    link = FeedLink.objects.on_this_chain().filter(pk=link_id).first()
    if link is None:
        return True
    # Before the lock: left behind, it would keep Try again from queueing a check.
    cache.delete(_queued_key(link_id))
    # A check that is running lets go of its lock before it looks for what waits.
    if not cache.add(_lock_key(link_id), 1, timeout=LOCK_S):
        return False
    try:
        now = timezone.now()
        if not asked and not _anything_waits(link, now):
            return True
        if asked or needs_check(link, now):
            check(link, Fetcher())
    finally:
        cache.delete(_lock_key(link_id))
    now = timezone.now()
    for run_id in list(_waiting(link, now).values_list("pk", flat=True)):
        map_feed_item.delay(run_id, link_checked=True)
    for update_id in list(_waiting_updates(link, now).values_list("pk", flat=True)):
        admit_feed_item_update.delay(update_id, link_checked=True)
    return True


# --- feeds already on -----------------------------------------------------------------


def start_notice(now: datetime) -> int:
    """Give each feed that was on before the rule its date, 30 days from now, and email
    its owner once. A feed turned on since has its date already. An email that didn't
    go out is queued again each cycle. Returns how many were dated."""
    if not feature_served(FLAG):
        return 0
    from permapress_api.auto_publish.tasks import send_feed_link_needed_email  # noqa: PLC0415

    undated = FeedPipeline.objects.on_this_chain().filter(
        enabled=True,
        link_required_from__isnull=True,
    )
    dated = 0
    allowed: dict[str, bool] = {}
    for pk, wallet in undated.order_by("pk").values_list("pk", "wallet_address"):
        if wallet not in allowed:
            allowed[wallet] = feature_on(FLAG, wallet)
        if allowed[wallet]:
            dated += undated.filter(pk=pk).update(link_required_from=now + NOTICE)
    # Only this gives a date still to come: Turn on's is the moment it was pressed.
    owed: dict[str, list[int]] = {}
    untold = FeedPipeline.objects.on_this_chain().filter(
        enabled=True,
        link_required_from__gt=now,
        link_notice_sent_at__isnull=True,
    )
    for pk, wallet in untold.order_by("pk").values_list("pk", "wallet_address"):
        owed.setdefault(wallet, []).append(pk)
    for wallet, ids in owed.items():
        send_feed_link_needed_email.delay(wallet=wallet, pipeline_ids=ids)
    return dated


# --- for the app ----------------------------------------------------------------------


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def known_linked(link: FeedLink, now: datetime) -> bool:
    """The last answer about the site was a pass, and items still publish on it. A site
    that can't be read isn't one that dropped its link."""
    return link.passed_at is not None and not hold_sentence(link, now)


def link_to_dict(link: FeedLink, now: datetime) -> dict[str, Any]:
    state = link.state
    if checking(link, now):
        state = "checking"
    elif link.error and state in (State.PASSED, State.NOT_CHECKED):
        # The chain couldn't be read, so the last answer stands; say what happened.
        state = State.FAILED
    return {
        "id": link.pk,
        "feedUrl": link.feed_url,
        "publicationSeedUid": link.publication_seed_uid,
        "site": label(link),
        "siteUrl": link.site or None,
        "ownPage": link.own_page or None,
        "namesMany": link.names_many,
        "state": str(state),
        "passed": known_linked(link, now),
        "checkedAt": _iso(link.checked_at),
        "pages": link.pages,
        "error": link.error or None,
        "passedAt": _iso(link.passed_at),
        "foundOn": link.found_on or None,
        "phrase": link.phrase or None,
        # Null once it has been found: it no longer expires.
        "phraseExpiresAt": (
            None if link.phrase_found_at else _iso(link.phrase_expires_at)
        ),
    }


def pipeline_link(pipeline: FeedPipeline) -> dict[str, Any] | None:
    """A feed's link for the pipeline list and page. Null where the flag is off, and for
    a Re-publish's pipeline with no feed. Reads and makes nothing."""
    if not pipeline.feed_url or not feature_on(FLAG, pipeline.wallet_address):
        return None
    link = FeedLink.objects.filter(
        **_named(
            pipeline.wallet_address,
            pipeline.publication_seed_uid,
            pipeline.feed_url,
        ),
    ).first()
    return {
        "id": link.pk if link else None,
        "site": label(link or FeedLink(feed_url=pipeline.feed_url)),
        "passed": link is not None and known_linked(link, timezone.now()),
        "requiredFrom": _iso(pipeline.link_required_from),
    }
