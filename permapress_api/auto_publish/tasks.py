"""Celery tasks for RSS feed pipelines."""

from __future__ import annotations

import logging

from celery import shared_task
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.mail import send_mail
from django.db.models import F
from django.template.loader import render_to_string
from django.utils import timezone

from permapress_api.auto_publish import key_signer
from permapress_api.auto_publish import turns
from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_MINUTES
from permapress_api.auto_publish.anchors import FLAG as ANCHOR_FLAG
from permapress_api.auto_publish.anchors import due_run_ids
from permapress_api.auto_publish.constants import PUBLISH_TASK_HARD_LIMIT
from permapress_api.auto_publish.constants import PUBLISH_TASK_SOFT_LIMIT
from permapress_api.auto_publish.item_updates import admit_update
from permapress_api.auto_publish.item_updates import settle_stranded_update
from permapress_api.auto_publish.item_updates import sweep_updates
from permapress_api.auto_publish.key_removal import reopen_if_reinstalled
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.run_sweep import sweep
from permapress_api.auto_publish.services import FEED_TOO_SLOW_ERROR
from permapress_api.auto_publish.services import _note_poll
from permapress_api.auto_publish.services import _skip_without_premium
from permapress_api.auto_publish.services import claim_poll_slot
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import poll_interval_minutes
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.services import poll_spread_seconds
from permapress_api.auto_publish.services import premium_ended_email_context
from permapress_api.auto_publish.services import settle_stranded_publish
from permapress_api.billing.services import customer_email
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.features import feature_on

PREMIUM_ENDED_SUBJECT = "Your Auto-publish feeds are off"

logger = logging.getLogger(__name__)


@shared_task()
def poll_all_feed_pipelines() -> int:
    """
    Periodic (django-celery-beat, every 10 min): queue a poll_feed_pipeline per
    enabled feed, least recently polled first, spread over the interval so one
    slow feed delays only itself. Returns the number queued.

    The first cycle after the feed-link-back flag is on also dates the feeds that were
    already on (permapress 0345).
    """
    from permapress_api.auto_publish.feed_links import start_notice  # noqa: PLC0415

    try:
        start_notice(timezone.now())
    except Exception:
        # The next cycle takes up whatever this one left. Polling goes on.
        logger.exception("poll_all_feed_pipelines: link notices failed")
    pipeline_ids = list(
        FeedPipeline.objects.on_this_chain()
        .filter(enabled=True)
        .order_by(F("last_polled_at").asc(nulls_first=True), "pk")
        .values_list("pk", flat=True),
    )
    minutes = poll_interval_minutes()
    # A task still queued when the next cycle starts is dropped; that cycle queues
    # it again.
    expires = minutes * 60 if minutes else None
    spread = poll_spread_seconds()
    count = len(pipeline_ids)
    for index, pipeline_id in enumerate(pipeline_ids):
        poll_feed_pipeline.apply_async(
            args=[pipeline_id],
            countdown=index * spread // count,
            expires=expires,
        )
    return count


@shared_task(soft_time_limit=90, time_limit=120)
def poll_feed_pipeline(pipeline_id: int) -> int:
    """Poll one feed, unless it is off, gone or was polled within the cooldown."""
    pipeline = (
        FeedPipeline.objects.on_this_chain()
        .filter(pk=pipeline_id, enabled=True)
        .first()
    )
    if pipeline is None:
        return 0
    # Before the claim: a skipped poll must not move "last checked" (principle 3).
    if _skip_without_premium(pipeline):
        return 0
    if not claim_poll_slot(pipeline_id, timezone.now()):
        return 0
    try:
        return poll_pipeline(pipeline)
    except SoftTimeLimitExceeded:
        logger.warning("poll_feed_pipeline: %s took too long", pipeline_id)
        _note_poll(pipeline, FEED_TOO_SLOW_ERROR)
    except Exception:  # noqa: BLE001, S110
        # poll_pipeline already logged it and wrote last_error; the page shows it.
        pass
    return 0


@shared_task()
def map_feed_item(run_id: int, link_checked: bool = False) -> None:  # noqa: FBT001, FBT002
    map_run(run_id, link_checked=link_checked)


# On the default queue, not feed_publish: a slow site holds up only its own feed.
@shared_task(
    soft_time_limit=90,
    time_limit=120,
    acks_late=True,
    reject_on_worker_lost=True,
    autoretry_for=(ChainUnavailableError,),
    retry_backoff=30,
    max_retries=3,
    bind=True,
)
def check_feed_link(self, link_id: int, asked: bool = False) -> None:  # noqa: FBT001, FBT002
    """Whether a feed's site links back (permapress 0345), then the items that wait."""
    from permapress_api.auto_publish import feed_links  # noqa: PLC0415

    # Three tries a minute apart outlast the lock of a check whose worker died.
    if not feed_links.run_check(link_id, asked=asked):
        raise self.retry(countdown=60)


def run_turn() -> None:
    """
    Take a turn, do its work and release it, whichever run the message named. So a
    message a dead worker lost costs no post its place: the next one does the oldest
    work that may start. With none, the message does nothing.
    """
    turn = turns.take(timezone.now())
    if turn is None:
        return
    try:
        turn.work.send(turn.claimed)
    finally:
        _end_turn(turn)


def _end_turn(turn: turns.Turn) -> None:
    """
    Release a turn, then send a message for what may start now: in that order, or its
    worker could find the account still busy. An error here is only logged, so it
    can't replace the one the send raised. The turn then expires, and the sweep sends
    the messages.
    """
    try:
        turn.release()
        turns.wake()
    except Exception:
        logger.exception("run %s: couldn't end its turn", turn.work.run_id)


# These run on the feed_publish queue, and a message of any takes whatever turn is
# next. Same limits: a hard kill must not lose an anchor's `resume`.
@shared_task(
    soft_time_limit=PUBLISH_TASK_SOFT_LIMIT,
    time_limit=PUBLISH_TASK_HARD_LIMIT,
)
def publish_feed_item(run_id: int) -> None:
    """A run was queued to publish, or a turn came free."""
    run_turn()


@shared_task(
    soft_time_limit=PUBLISH_TASK_SOFT_LIMIT,
    time_limit=PUBLISH_TASK_HARD_LIMIT,
)
def anchor_feed_item(run_id: int) -> None:
    """A sealed run's preserved copy is due (permapress 0264)."""
    run_turn()


@shared_task(
    soft_time_limit=PUBLISH_TASK_SOFT_LIMIT,
    time_limit=PUBLISH_TASK_HARD_LIMIT,
)
def publish_feed_item_update(update_id: int) -> None:
    """A change to a published item was queued to publish (permapress 0269)."""
    run_turn()


@shared_task(soft_time_limit=25, time_limit=30)
def feed_migration_queue() -> int | None:
    """Start the next approved Re-publish post when nothing else waits (every 30 s)."""
    from permapress_api.auto_publish.site_migration import ticker  # noqa: PLC0415

    return ticker.tick()


@shared_task(soft_time_limit=45, time_limit=60)
def settle_publishing_run(run_id: int) -> None:
    """Ask the chain what became of a publish whose worker died. Never publishes."""
    settle_stranded_publish(run_id)


@shared_task(soft_time_limit=45, time_limit=60)
def admit_feed_item_update(update_id: int, link_checked: bool = False) -> None:  # noqa: FBT001, FBT002
    """Whether a changed item may publish, by its feed's link back (permapress 0345)."""
    admit_update(update_id, link_checked=link_checked)


@shared_task(soft_time_limit=45, time_limit=60)
def settle_publishing_update(update_id: int) -> None:
    """Ask the chain what became of an update whose worker died. Never publishes."""
    settle_stranded_update(update_id)


@shared_task()
def sweep_stalled_runs() -> dict[str, int]:
    """
    Periodic (django-celery-beat, every minute): settle the runs a dead worker left, or
    queue them again, and send a message for each piece of work that may start.
    Returns how many of each; ``queued_again`` counts those messages too. Updates
    (0269) get the same.
    """
    now = timezone.now()
    # Updates first: sweep sends the messages for whatever may start, theirs included.
    updates = sweep_updates(now)
    counts = sweep(now)
    for name, count in updates.items():
        counts[name] += count
    return counts


@shared_task()
def sweep_anchors() -> int:
    """
    Periodic (django-celery-beat, every 5 min): queue anchor_feed_item for each pending
    anchor that is due. Returns the number queued; none while preserved-copy is off.
    """
    if not feature_on(ANCHOR_FLAG):
        return 0
    run_ids = due_run_ids(timezone.now())
    for run_id in run_ids:
        # A try still queued at the next sweep is dropped; that sweep queues it again.
        anchor_feed_item.apply_async(args=[run_id], expires=ANCHOR_SWEEP_MINUTES * 60)
    return len(run_ids)


@shared_task(
    autoretry_for=(ChainUnavailableError,),
    retry_backoff=30,
    max_retries=6,
)
def recheck_removed_key(removal_id: int) -> bool:
    """
    After a refused confirm (permapress 0301): reopen the closed record when the chain
    shows its key back on the account. Retries while the chain can't be read.
    """
    removal = SessionKeyRemoval.objects.filter(pk=removal_id).first()
    if removal is None:
        return False
    return reopen_if_reinstalled(removal)


@shared_task(
    autoretry_for=(key_signer.KeySignerError,),
    retry_backoff=60,
    retry_backoff_max=3600,
    max_retries=48,
)
def disable_kms_key(key_id: str) -> None:
    """
    Disable a replaced or revoked grant's KMS key when the inline try failed: about two
    days of retries, an hour apart at most, before the log line is all that's left.
    """
    key_signer.disable_key(key_id)


@shared_task()
def send_premium_ended_email(
    *,
    wallet: str,
    pipeline_ids: list[int],
    migration_ids: list[int] | tuple[int, ...] = (),
) -> bool:
    """
    Tell the owner which feeds Premium ending turned off (0222), and which
    Re-publishes it paused. Always sent: it has no preference to check. Goes to the
    Stripe customer's address; with none, nothing is sent.
    """
    if not pipeline_ids and not migration_ids:
        return False
    to = customer_email(wallet)
    if not to:
        logger.warning("Premium ended for %s: no customer email, not sent", wallet)
        return False
    context = premium_ended_email_context(pipeline_ids, list(migration_ids))
    send_mail(
        subject=PREMIUM_ENDED_SUBJECT,
        message=render_to_string("emails/premium-ended.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL or "webmaster@localhost",
        recipient_list=[to],
        html_message=render_to_string("emails/premium-ended.html", context),
        fail_silently=False,
    )
    return True


@shared_task()
def send_republish_email(*, migration_id: int, kind: str) -> bool:
    """A Re-publish finished, or paused because its key isn't active."""
    from permapress_api.auto_publish.notifications import send_republish  # noqa: PLC0415

    return send_republish(migration_id, kind)


@shared_task()
def send_feed_link_held_email(*, link_id: int, pipeline_id: int) -> bool:
    """Items are held because the feed's site doesn't link back (0345)."""
    from permapress_api.auto_publish.notifications import send_feed_link_held  # noqa: PLC0415

    return send_feed_link_held(link_id, pipeline_id)


@shared_task()
def send_feed_link_needed_email(*, wallet: str, pipeline_ids: list[int]) -> bool:
    """The feeds that were already on when the link became required (0345)."""
    from permapress_api.auto_publish.notifications import send_feed_link_needed  # noqa: PLC0415

    return send_feed_link_needed(wallet, pipeline_ids)


@shared_task()
def send_support_changes_email(*, pipeline_id: int, change_id: int) -> bool:
    """One email per batch of support changes to a pipeline (0221)."""
    from permapress_api.auto_publish.notifications import send_support_changes  # noqa: PLC0415

    return send_support_changes(pipeline_id, change_id)


@shared_task()
def send_support_request_email(*, request_id: int) -> bool:
    """Tell the owner a support request is waiting in the app (0261)."""
    from permapress_api.auto_publish.support_requests import send_support_request  # noqa: PLC0415

    return send_support_request(request_id)


# --- Re-publish (archive migration) ------------------------------------------------


# Acked when done, so a worker lost mid-run hands it to another; each step resumes.
@shared_task(
    soft_time_limit=90,
    time_limit=120,
    acks_late=True,
    reject_on_worker_lost=True,
)
def check_migration_link(migration_id: int) -> None:
    """The link-back check: on a pass, discovery starts."""
    from permapress_api.auto_publish.site_migration import linkback  # noqa: PLC0415

    linkback.run_check(migration_id)


# Acked when done, so a worker lost mid-run hands it to another; each step resumes.
@shared_task(
    soft_time_limit=90,
    time_limit=120,
    acks_late=True,
    reject_on_worker_lost=True,
)
def discover_migration(migration_id: int) -> None:
    """Discovery, to a deadline; re-queues itself from its cursor until done."""
    from permapress_api.auto_publish.site_migration import discovery  # noqa: PLC0415

    discovery.run_task(migration_id)


# Acked when done, so a worker lost mid-run hands it to another; each step resumes.
@shared_task(
    soft_time_limit=90,
    time_limit=120,
    acks_late=True,
    reject_on_worker_lost=True,
)
def inspect_migration(migration_id: int) -> None:
    """Inspect, a batch at a time; re-queues itself while any candidate is found."""
    from permapress_api.auto_publish.site_migration import inspect  # noqa: PLC0415

    inspect.run_task(migration_id)
