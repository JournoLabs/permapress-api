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
from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_MINUTES
from permapress_api.auto_publish.anchors import FLAG as ANCHOR_FLAG
from permapress_api.auto_publish.anchors import anchor_run
from permapress_api.auto_publish.anchors import due_run_ids
from permapress_api.auto_publish.constants import PUBLISH_TASK_HARD_LIMIT
from permapress_api.auto_publish.constants import PUBLISH_TASK_SOFT_LIMIT
from permapress_api.auto_publish.key_removal import reopen_if_reinstalled
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.run_sweep import next_queued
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
from permapress_api.auto_publish.services import publish_run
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
    """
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
    except Exception:
        # poll_pipeline already wrote last_error; the page shows it.
        logger.exception("poll_feed_pipeline: failed %s", pipeline_id)
    return 0


@shared_task()
def map_feed_item(run_id: int) -> None:
    map_run(run_id)


@shared_task(
    soft_time_limit=PUBLISH_TASK_SOFT_LIMIT,
    time_limit=PUBLISH_TASK_HARD_LIMIT,
)
def publish_feed_item(run_id: int) -> None:
    """
    One turn at publishing, for the post that has waited longest, whichever run the
    message names. So a message a dead worker lost costs no post its place: the next one
    publishes it. A run cancelled after the pick gives its turn to the next.
    """
    while (run := next_queued(timezone.now())) is not None:
        if publish_run(run.pk):
            return


# On the feed_publish queue with publish_feed_item, so the sidecar never builds a bag
# while a publish runs. Same limits: a hard kill must not lose a `resume`.
@shared_task(
    soft_time_limit=PUBLISH_TASK_SOFT_LIMIT,
    time_limit=PUBLISH_TASK_HARD_LIMIT,
)
def anchor_feed_item(run_id: int) -> None:
    """One try at a sealed run's preserved copy (permapress 0264)."""
    anchor_run(run_id)


@shared_task(soft_time_limit=25, time_limit=30)
def feed_migration_queue() -> int | None:
    """Start the next approved Re-publish post when nothing else waits (every 30 s)."""
    from permapress_api.auto_publish.site_migration import ticker  # noqa: PLC0415

    return ticker.tick()


@shared_task(soft_time_limit=45, time_limit=60)
def settle_publishing_run(run_id: int) -> None:
    """Ask the chain what became of a publish whose worker died. Never publishes."""
    settle_stranded_publish(run_id)


@shared_task()
def sweep_stalled_runs() -> dict[str, int]:
    """
    Periodic (django-celery-beat, every minute): settle the runs a dead worker left, or
    queue them again. Returns how many of each.
    """
    return sweep(timezone.now())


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
