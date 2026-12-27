"""Inspect: one read of each candidate, and whether it is kept or excluded, and why.

Rules, first match wins: unreadable, not a post, a duplicate of another candidate's
canonical URL, a duplicate of a run already sealed or queued for the publication,
paywalled or of unknown access, outside the pipeline's When; otherwise inspected.
"""

from __future__ import annotations

import logging
import math
import time
from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.core.cache import cache
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.utils.dateparse import parse_datetime

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.authors import authors_mapping
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.publish_when import item_matches_when
from permapress_api.auto_publish.services import item_author
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.services import sent_publication
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import unreadable_reason
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.auto_publish.site_migration.urls import site_label

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from django.db.models import Q

    from permapress_api.auto_publish.site_migration.fetching import Fetched

logger = logging.getLogger(__name__)

INSPECT_BATCH = 25
TASK_DEADLINE_S = 45
MAX_TRIES = 3
# Wait after an error of ours (feed-ingest down during a deploy, say).
ERROR_RETRY_S = 60.0
# A pass that errors outside any one candidate re-queues this many times in a row.
MAX_TASK_ERRORS = 5
TASK_ERRORS_TTL_S = 24 * 60 * 60


def task_errors_key(migration_id: int) -> str:
    return f"migration:inspect-errors:{migration_id}"


def _task_error(migration: Migration) -> bool:
    """Count an error in a row, and fail the Re-publish past the cap.

    Whether to re-queue.
    """
    key = task_errors_key(migration.pk)
    cache.add(key, 0, TASK_ERRORS_TTL_S)
    if cache.incr(key) <= MAX_TASK_ERRORS:
        return True
    cache.delete(key)
    Migration.objects.filter(
        pk=migration.pk,
        status=Migration.Status.INSPECTING,
    ).update(
        status=Migration.Status.FAILED,
        failure=f"Couldn't finish reading {site_label(migration.scope)}.",
        updated_at=timezone.now(),
    )
    return False


URL_MAX = 2048

# Runs that hold a post already: sealed, or on their way to it.
DUPLICATE_RUN_STATUSES = (
    FeedItemRun.Status.SEALED,
    FeedItemRun.Status.AWAITING_SIGNER,
    FeedItemRun.Status.PUBLISHING,
)

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason


def _parse_date(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        parsed = parse_datetime(raw)
    except ValueError:
        parsed = None
    if parsed is None:
        try:
            day = parse_date(raw[:10])
        except ValueError:
            day = None
        if day is None:
            return None
        parsed = datetime(day.year, day.month, day.day, tzinfo=UTC)
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=UTC)
    return parsed


def refused_reason(exc: ingest_client.FetchRefusedError, site: str) -> str:
    return f"Couldn't read this page on {site}: {exc.reason}"


def candidate_raw_item(candidate: MigrationCandidate) -> dict[str, Any]:
    """The candidate as a flattened feed item, without ``content:encoded``."""
    names = ", ".join(candidate.author_names or [])
    raw: dict[str, Any] = {
        "guid": candidate.canonical_url,
        # As discovered: the canonical may drop a slash the site needs, and a map's
        # link-extract edge reads this. Deduplication canonicalises it.
        "link": candidate.url,
        "title": candidate.title,
        "isoDate": (
            candidate.date_published.isoformat()
            if candidate.date_published
            else candidate.date_published_raw
        ),
        "pubDate": candidate.date_published_raw,
        "creator": names,
        "dc:creator": names,
        "categories": list(candidate.tags or []),
    }
    if candidate.feature_image_url:
        raw["enclosure"] = {"url": candidate.feature_image_url}
    return raw


def _run_link(run: FeedItemRun, scope: str) -> str | None:
    raw = run.raw_item if isinstance(run.raw_item, dict) else {}
    link = str(raw.get("link") or "") or run.item_key
    if not link or not in_scope(link, scope):
        return None
    return canonicalize(link, scope)


def run_publication(run: FeedItemRun) -> str:
    """The publication the run's post is on, or would publish to.

    A Re-publish's run: the one it was signed for. A feed run already mapped to
    publish, or whose publish went out and may have landed: the one in its bag, since
    the feed's may have changed after. Any other maps again before it publishes, to
    the feed's current one.
    """
    if run.migration is not None:
        return run.migration.publication_seed_uid
    bag = run.property_bag
    if run.status in DUPLICATE_RUN_STATUSES and isinstance(bag, dict):
        mapped_to = bag.get("publication")
        if isinstance(mapped_to, str) and mapped_to:
            return mapped_to
    return sent_publication(run) or run.pipeline.publication_seed_uid


def run_index(
    migration: Migration,
    statuses: Iterable[str] = DUPLICATE_RUN_STATUSES,
    exclude: Q | None = None,
) -> dict[str, FeedItemRun]:
    """Canonical URL → a run on the wallet's pipelines for this publication, chain."""
    runs = (
        FeedItemRun.objects.filter(
            pipeline__wallet_address=migration.wallet_address,
            pipeline__chain_id=migration.chain_id,
            status__in=list(statuses),
        )
        .select_related("pipeline", "migration")
        .order_by("pk")
    )
    if exclude is not None:
        runs = runs.exclude(exclude)
    index: dict[str, FeedItemRun] = {}
    for run in runs.iterator():
        if run_publication(run) != migration.publication_seed_uid:
            continue
        link = _run_link(run, migration.scope)
        if link:
            index.setdefault(link, run)
    return index


def duplicate_of(
    candidate: MigrationCandidate,
    runs: dict[str, FeedItemRun] | None = None,
) -> FeedItemRun | MigrationCandidate | None:
    migration = candidate.migration
    other = (
        migration.candidates.filter(canonical_url=candidate.canonical_url)
        .exclude(pk=candidate.pk)
        .order_by("pk")
        .first()
    )
    if other is not None:
        return other
    index = run_index(migration) if runs is None else runs
    return index.get(candidate.canonical_url)


def _exclude(candidate: MigrationCandidate, reason: str) -> None:
    candidate.state = State.EXCLUDED
    candidate.excluded_reason = reason


def _fill(candidate: MigrationCandidate, page: dict[str, Any]) -> None:
    raw_date = str(page.get("datePublished") or "")
    candidate.title = str(page.get("title") or "")[:1024]
    candidate.date_published_raw = raw_date[:128]
    candidate.date_published = _parse_date(raw_date)
    candidate.author_names = [str(a) for a in page.get("authors") or [] if a]
    image = str(page.get("featureImageUrl") or "")
    candidate.feature_image_url = image if len(image) <= URL_MAX else ""
    candidate.word_estimate = page.get("wordEstimate")
    candidate.image_count = page.get("imageCount")
    candidate.tags = [str(t) for t in page.get("tags") or [] if t]
    access = str(page.get("access") or "")
    candidate.access = access if access in MigrationCandidate.Access.values else ""
    candidate.access_signal = str(page.get("accessSignal") or "")[:128]


def _when_rejects(candidate: MigrationCandidate) -> bool:
    pipeline = candidate.migration.pipeline
    if pipeline is None or not pipeline.publish_when:
        return False
    return not item_matches_when(pipeline.publish_when, candidate_raw_item(candidate))


def _canonical_of(candidate: MigrationCandidate, fetched: Fetched, page: dict) -> str:
    scope = candidate.migration.scope
    base = fetched.final_url if in_scope(fetched.final_url, scope) else candidate.url
    return canonicalize(base, scope, page.get("canonicalUrl") or None)


def _judge(  # noqa: PLR0911 -- one return per rule, in the rules' order
    candidate: MigrationCandidate,
    fetched: Fetched,
    page: dict[str, Any],
    runs: dict[str, FeedItemRun] | None,
) -> None:
    if not page.get("isPost", True):
        _exclude(candidate, Reason.NOT_A_POST)
        return
    canonical = _canonical_of(candidate, fetched, page)
    if canonical != candidate.canonical_url and len(canonical) <= URL_MAX:
        holder = (
            candidate.migration.candidates.filter(canonical_url=canonical)
            .exclude(pk=candidate.pk)
            .first()
        )
        if holder is not None:
            _exclude(candidate, Reason.DUPLICATE)
            candidate.duplicate_of_candidate = holder
            return
        candidate.canonical_url = canonical
    found = duplicate_of(candidate, runs)
    if isinstance(found, MigrationCandidate):
        _exclude(candidate, Reason.DUPLICATE)
        candidate.duplicate_of_candidate = found
        return
    if isinstance(found, FeedItemRun):
        _exclude(candidate, Reason.DUPLICATE)
        candidate.duplicate_of_run = found
        return
    if candidate.access == MigrationCandidate.Access.PAYWALLED:
        _exclude(candidate, Reason.PAYWALLED)
        return
    if candidate.access == MigrationCandidate.Access.UNKNOWN:
        _exclude(candidate, Reason.ACCESS_UNKNOWN)
        return
    if _when_rejects(candidate):
        _exclude(candidate, Reason.OUTSIDE_WHEN)
        return
    candidate.state = State.INSPECTED
    candidate.excluded_reason = Reason.NONE


def apply_inspect(
    candidate: MigrationCandidate,
    fetched: Fetched,
    elapsed_ms: int,
    runs: dict[str, FeedItemRun] | None = None,
) -> None:
    """Fill the candidate from its Inspect read, decide its state, save it."""
    candidate.inspected_ms = max(int(elapsed_ms), 0)
    candidate.inspected_at = timezone.now()
    candidate.inspect_error = ""
    page = fetched.page
    if not fetched.ok or page is None:
        site = site_label(candidate.migration.scope)
        _exclude(candidate, Reason.UNREADABLE)
        candidate.inspect_error = unreadable_reason(fetched, site)
        candidate.save()
        return
    if not in_scope(fetched.final_url, candidate.migration.scope):
        host = urlsplit(fetched.final_url).hostname or fetched.final_url
        _exclude(candidate, Reason.UNREADABLE)
        candidate.inspect_error = f"This page moved to {host}."
        candidate.save()
        return
    _fill(candidate, page)
    original = candidate.canonical_url
    _judge(candidate, fetched, page, runs)
    try:
        with transaction.atomic():
            candidate.save()
    except IntegrityError:
        # Another worker took this canonical URL between the check and the save.
        candidate.canonical_url = original
        _exclude(candidate, Reason.DUPLICATE)
        candidate.duplicate_of_candidate = (
            candidate.migration.candidates.filter(
                canonical_url=_canonical_of(candidate, fetched, page),
            )
            .exclude(pk=candidate.pk)
            .first()
        )
        candidate.save()


def refresh_when(migration: Migration) -> None:
    """Re-judge When for inspected candidates and those When excluded."""
    pipeline = migration.pipeline
    if pipeline is None:
        return
    changed = []
    qs = migration.candidates.filter(
        state__in=[State.INSPECTED, State.EXCLUDED],
    ).filter(
        excluded_reason__in=[Reason.NONE, Reason.OUTSIDE_WHEN],
    )
    for candidate in qs.select_related("migration__pipeline").iterator():
        rejects = _when_rejects(candidate)
        if candidate.state == State.INSPECTED and rejects:
            _exclude(candidate, Reason.OUTSIDE_WHEN)
            changed.append(candidate)
        elif candidate.excluded_reason == Reason.OUTSIDE_WHEN and not rejects:
            candidate.state = State.INSPECTED
            candidate.excluded_reason = Reason.NONE
            changed.append(candidate)
    if changed:
        MigrationCandidate.objects.bulk_update(changed, ["state", "excluded_reason"])


def held_name(candidate: MigrationCandidate, migration: Migration) -> str:
    """The name Hold would hold this candidate for, or ``""``. Computed, not stored."""
    pipeline = migration.pipeline
    if pipeline is None:
        return ""
    mapping = pipeline_mapping_document(pipeline)
    if authors_mapping(mapping) is None:
        return ""
    resolution = item_author(
        pipeline,
        candidate_raw_item(candidate),
        mapping,
        migration,
    )
    return resolution.held_author if resolution.held else ""


def _couldnt_read(migration: Migration) -> str:
    return f"Couldn't read this page on {site_label(migration.scope)}."


def _count_try(candidate: MigrationCandidate, error: str) -> bool:
    """Count a try; True when the candidate gave up and is now unreadable."""
    candidate.inspect_tries += 1
    if candidate.inspect_tries >= MAX_TRIES:
        _exclude(candidate, Reason.UNREADABLE)
        candidate.inspect_error = error
        candidate.inspected_at = timezone.now()
        candidate.save()
        return True
    candidate.save(update_fields=["inspect_tries"])
    return False


def _busy(candidate: MigrationCandidate, exc: HostBusyError) -> bool:
    site = site_label(candidate.migration.scope)
    return _count_try(candidate, f"{site} kept asking us to wait ({exc.host}).")


def _inspect_one(
    candidate: MigrationCandidate,
    fetcher: Fetcher,
    runs: dict[str, FeedItemRun],
    clock: Callable[[], float],
) -> float | None:
    """Inspect one candidate; the seconds to wait before the next, or None."""
    migration = candidate.migration
    started = clock()
    try:
        fetched = fetcher.inspect(candidate.url)
        elapsed = int((clock() - started) * 1000)
        apply_inspect(candidate, fetched, elapsed, runs)
    except HostBusyError as exc:
        if not _busy(candidate, exc):
            return max(1.0, exc.retry_in)
    except SoftTimeLimitExceeded:
        candidate.refresh_from_db()
        _count_try(candidate, _couldnt_read(migration))
        raise
    except ingest_client.FetchRefusedError as exc:
        _exclude(candidate, Reason.UNREADABLE)
        candidate.inspect_error = refused_reason(exc, site_label(migration.scope))
        candidate.inspected_at = timezone.now()
        candidate.save()
    except Exception:
        logger.exception("Re-publish %s: Inspect of %s", migration.pk, candidate.pk)
        candidate.refresh_from_db()
        if not _count_try(candidate, _couldnt_read(migration)):
            return ERROR_RETRY_S
    return None


def inspect_pass(
    migration: Migration,
    fetcher: Fetcher,
    deadline: float,
    clock: Callable[[], float] = time.monotonic,
) -> float | None:
    """Inspect one batch until ``deadline``.

    Returns None when no candidate is left in found (status moved to ready),
    0 when more remain, or the seconds to wait when the host is busy.
    """
    runs = run_index(migration)
    batch = list(
        migration.candidates.filter(state=State.FOUND).order_by("discovered_at", "pk")[
            :INSPECT_BATCH
        ],
    )
    for candidate in batch:
        if clock() >= deadline:
            break
        candidate.migration = migration
        wait = _inspect_one(candidate, fetcher, runs, clock)
        if wait is not None:
            return wait
    if migration.candidates.filter(state=State.FOUND).exists():
        return 0.0
    Migration.objects.filter(
        pk=migration.pk,
        status=Migration.Status.INSPECTING,
    ).update(status=Migration.Status.READY, updated_at=timezone.now())
    return None


def restart_unreadable(migration: Migration) -> bool:
    """A ready Re-publish's unreadable pages back to found, and Inspect queued.

    False, changing nothing, when it isn't ready.
    """
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    with transaction.atomic():
        moved = Migration.objects.filter(
            pk=migration.pk,
            status=Migration.Status.READY,
        ).update(status=Migration.Status.INSPECTING, updated_at=timezone.now())
        if not moved:
            return False
        migration.candidates.filter(
            state=State.EXCLUDED,
            excluded_reason=Reason.UNREADABLE,
        ).update(
            state=State.FOUND,
            excluded_reason=Reason.NONE,
            inspect_tries=0,
            inspect_error="",
            inspected_at=None,
        )
    tasks.inspect_migration.delay(migration.pk)
    return True


def run_task(migration_id: int) -> None:
    """The body of ``inspect_migration``."""
    from permapress_api.auto_publish import tasks  # noqa: PLC0415

    migration = (
        Migration.objects.on_this_chain()
        .select_related("pipeline")
        .filter(pk=migration_id)
        .first()
    )
    if migration is None or migration.status != Migration.Status.INSPECTING:
        return
    try:
        wait = inspect_pass(
            migration,
            Fetcher(),
            time.monotonic() + TASK_DEADLINE_S,
        )
    except SoftTimeLimitExceeded:
        tasks.inspect_migration.delay(migration.pk)
        return
    except Exception:
        logger.exception("Re-publish %s: Inspect stopped", migration.pk)
        if not _task_error(migration):
            return
        wait = ERROR_RETRY_S
    else:
        cache.delete(task_errors_key(migration.pk))
    if wait is None:
        return
    if wait > 0:
        tasks.inspect_migration.apply_async(
            (migration.pk,),
            countdown=math.ceil(wait),
        )
        return
    tasks.inspect_migration.delay(migration.pk)
