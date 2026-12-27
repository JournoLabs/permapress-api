"""Runs a dead worker left behind: each settles, or offers Try again.

Beat runs ``sweep`` every minute. A run that hasn't moved within the window has no
worker (``run_claims.stranded``). One no worker started is queued again, in its place;
one a worker started and lost fails, and only the author's Try again starts it over.
The sweep never publishes. Every write is an update that needs the run as it was read,
so a worker, the author or another sweep that moved it first wins.
"""

from __future__ import annotations

import logging
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.run_claims import as_read
from permapress_api.auto_publish.run_claims import moved_recently
from permapress_api.auto_publish.run_claims import stranded
from permapress_api.auto_publish.run_claims import window_start
from permapress_api.auto_publish.run_claims import with_moved_at

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

SWEEP_TASK_NAME = "auto_publish.sweep_stalled_runs"
SWEEP_MINUTES = 1
# Runs of each status one sweep takes, oldest first.
SWEEP_BATCH = 50
# Of ``publishing`` runs, which each cost a chain read.
SETTLE_BATCH = 20
# A message queued again lives this long: a long queue would collect one per sweep.
REQUEUE_EXPIRES_S = 60
# How long a post no worker started may still go on by itself.
GOES_ON_FOR = timedelta(hours=24)

Status = FeedItemRun.Status

NOTHING_SENT = (
    "PermaPress stopped before publishing this post. Nothing went out, so Try again "
    "starts clean."
)
MAY_HAVE_GONE = (
    "PermaPress stopped while publishing this post, and it hasn't appeared on the "
    "chain. Try again checks again before publishing, so it can't go out twice."
)
TOO_OLD = (
    "This post waited more than a day to publish, so PermaPress took it out of the "
    "queue."
)
FEED_OFF = "Auto-publish was turned off before this post went out."
REPUBLISH_STOPPED = {
    Migration.Status.PAUSED: "The Re-publish was paused before this post went out.",
    Migration.Status.CANCELLED: (
        "The Re-publish was cancelled before this post went out."
    ),
}
REPUBLISH_ENDED = "The Re-publish stopped before this post went out."
# A finished Re-publish counts as on: Try again and Release work there.
REPUBLISH_ON = (Migration.Status.RUNNING, Migration.Status.DONE)


def why_not(run: FeedItemRun, now: datetime) -> str | None:
    """Why a run no worker started may not go on by itself, or None when it may.

    ``run`` carries ``moved_at`` (``with_moved_at``, ``stranded``).
    """
    if run.migration is not None:
        if run.migration.status not in REPUBLISH_ON:
            return REPUBLISH_STOPPED.get(
                Migration.Status(run.migration.status),
                REPUBLISH_ENDED,
            )
    elif not run.pipeline.enabled:
        return FEED_OFF
    if run.moved_at < now - GOES_ON_FOR:  # type: ignore[attr-defined]
        return TOO_OLD
    return None


def _left_behind(status: str, now: datetime, limit: int) -> QuerySet[FeedItemRun]:
    return (
        stranded(FeedItemRun.objects.filter(status=status), now)
        .filter(pipeline__chain_id=current_chain_id())
        .select_related("pipeline", "migration")
        .order_by("moved_at", "pk")[:limit]
    )


def stopped_sentence(run: FeedItemRun) -> str:
    return NOTHING_SENT if run.nonce_from_block is None else MAY_HAVE_GONE


def _fail(run: FeedItemRun) -> bool:
    """Fail a run as it was read. The bag, block and sender stay: they say where an
    earlier try went, and Try again asks the chain about it."""
    failed = as_read(run).update(status=Status.FAILED, error=stopped_sentence(run))
    if failed:
        logger.warning("run %s was left %s: failed", run.pk, run.status)
    return bool(failed)


def _map_again(run: FeedItemRun) -> None:
    from permapress_api.auto_publish.tasks import map_feed_item  # noqa: PLC0415

    map_feed_item.apply_async(args=[run.pk], expires=REQUEUE_EXPIRES_S)


def _take_out(run: FeedItemRun, reason: str) -> bool:
    """Take a queued run out of the line as Cancel does: Held, with Try again."""
    taken = as_read(run).update(status=Status.HELD, error=reason, queued_at=None)
    if taken:
        logger.warning("run %s was left %s: held", run.pk, run.status)
    return bool(taken)


def next_queued(now: datetime) -> FeedItemRun | None:
    """
    The run whose turn it is to publish: the oldest queued in the last 24 hours. One
    that has waited past the window and may not go on is held and passed over, so no
    message publishes a post whose feed was turned off while it was stranded.
    """
    line = (
        with_moved_at(FeedItemRun.objects.filter(status=Status.AWAITING_SIGNER))
        .select_related("pipeline", "migration")
        .order_by("moved_at", "pk")
    )
    while True:
        run = line.filter(moved_at__gte=now - GOES_ON_FOR).first()
        if run is None or run.moved_at >= window_start(now):
            return run
        reason = why_not(run, now)
        if reason is None:
            return run
        _take_out(run, reason)


def _publishing_now() -> bool:
    return moved_recently(
        FeedItemRun.objects.filter(
            pipeline__chain_id=current_chain_id(),
            status=Status.PUBLISHING,
        ),
    ).exists()


def _sweep_queued(now: datetime) -> tuple[int, int]:
    """Hold the stranded queued runs that may not go on, and send a message for each
    of the rest unless one is publishing: then they are only waiting their turn."""
    from permapress_api.auto_publish.tasks import publish_feed_item  # noqa: PLC0415

    held = 0
    waiting = []
    for run in _left_behind(Status.AWAITING_SIGNER, now, SWEEP_BATCH):
        reason = why_not(run, now)
        if reason is None:
            waiting.append(run.pk)
        else:
            held += _take_out(run, reason)
    if not waiting or _publishing_now():
        return held, 0
    for run_id in waiting:
        publish_feed_item.apply_async(args=[run_id], expires=REQUEUE_EXPIRES_S)
    return held, len(waiting)


def _ask_the_chain(run: FeedItemRun) -> None:
    """A publish may have gone out, whatever its feed says now: find out what landed."""
    from permapress_api.auto_publish.tasks import settle_publishing_run  # noqa: PLC0415

    settle_publishing_run.apply_async(args=[run.pk], expires=REQUEUE_EXPIRES_S)


def sweep(now: datetime) -> dict[str, int]:
    """Settle what dead workers left on this chain. Counts of what it did."""
    counts = {"queued_again": 0, "failed": 0, "asked": 0, "held": 0}
    for run in _left_behind(Status.DETECTED, now, SWEEP_BATCH):
        if why_not(run, now) is None:
            _map_again(run)
            counts["queued_again"] += 1
        else:
            counts["failed"] += _fail(run)
    for run in _left_behind(Status.MAPPED, now, SWEEP_BATCH):
        counts["failed"] += _fail(run)
    for run in _left_behind(Status.PUBLISHING, now, SETTLE_BATCH):
        _ask_the_chain(run)
        counts["asked"] += 1
    held, sent = _sweep_queued(now)
    counts["held"] += held
    counts["queued_again"] += sent
    return counts
