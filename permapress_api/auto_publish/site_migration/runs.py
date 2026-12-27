"""A Re-publish's run at its turn: whether a feed's post goes first, the page read
again, and a busy site waited on."""

from __future__ import annotations

import math
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.core.cache import cache
from django.utils import timezone

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.run_claims import moved_recently
from permapress_api.auto_publish.site_migration.extract import migration_raw_item
from permapress_api.auto_publish.site_migration.fetching import RETRY_AFTER_CAP_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher

if TYPE_CHECKING:
    from permapress_api.auto_publish.run_claims import Claim
    from permapress_api.auto_publish.site_migration.fetching import HostBusyError

BUSY_TRIES = 3
BUSY_CACHE_S = 60 * 60
CANCELLED = "The Re-publish was cancelled."
NO_CANDIDATE = "This post is no longer part of the Re-publish."
RETRY_PAUSED = "Resume the Re-publish to try this post again."
RETRY_CANCELLED = "This Re-publish was cancelled."
# A Re-publish whose held runs Release may try again.
RELEASABLE = (Migration.Status.RUNNING, Migration.Status.DONE)
# Queued to publish, or publishing.
FEED_WAITING = (FeedItemRun.Status.AWAITING_SIGNER, FeedItemRun.Status.PUBLISHING)


def feed_waiting(chain_id: int) -> bool:
    """A feed's post waits to publish on this chain, so Re-publish posts go after it.

    One a dead worker left stops counting once its time is up (``moved_recently``).
    """
    return moved_recently(
        FeedItemRun.objects.filter(
            pipeline__chain_id=chain_id,
            migration__isnull=True,
            status__in=FEED_WAITING,
        ),
    ).exists()


def busy_key(run_id: int) -> str:
    return f"migration:run:{run_id}:busy"


def candidate_for(run: FeedItemRun) -> MigrationCandidate | None:
    return (
        MigrationCandidate.objects.select_related("migration").filter(run=run).first()
    )


def read_page(
    candidate: MigrationCandidate,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The post read now, every time: Try again reads it again.

    Raises ``ExtractFailedError``, ``HostBusyError`` and ``httpx.TransportError``.
    """
    return migration_raw_item(candidate, Fetcher())


def requeue_busy(run: FeedItemRun, exc: HostBusyError, claim: Claim) -> bool:
    """Map the run again once the site's turn comes, at most three times a run.

    False when it has waited three times. A run another process settled meanwhile
    isn't queued, and needs nothing more from this worker.
    """
    key = busy_key(run.pk)
    cache.add(key, 0, timeout=BUSY_CACHE_S)
    tries = cache.incr(key)
    if tries > BUSY_TRIES:
        return False
    wait = min(math.ceil(exc.retry_in), RETRY_AFTER_CAP_S)
    # Dated when it is due, so it isn't taken for stranded while it waits.
    waiting = claim.write(
        run,
        status=FeedItemRun.Status.DETECTED,
        queued_at=timezone.now() + timedelta(seconds=wait),
    )
    if not waiting:
        return True
    from permapress_api.auto_publish.tasks import map_feed_item  # noqa: PLC0415

    map_feed_item.apply_async((run.pk,), countdown=wait)
    return True


def retry_refusal(run: FeedItemRun) -> str | None:
    """Why Try again can't go for this Re-publish run, or None."""
    migration = run.migration
    if migration is None:
        return None
    if migration.status == Migration.Status.PAUSED:
        return RETRY_PAUSED
    if migration.status == Migration.Status.CANCELLED:
        return RETRY_CANCELLED
    return None
