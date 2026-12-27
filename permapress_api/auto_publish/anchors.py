"""The preserved copy of each Publish Auto-publish seals (permapress 0264).

feed-publish /anchor makes it; this module keeps its state on the run. A seal marks
the run's anchor pending and queues one try (the nudge); ``sweep_anchors`` tries every
pending run that is due, so a lost task costs one sweep interval at most. An anchor
never changes a run's ``status`` or ``error`` and never pauses a feed.
"""

from __future__ import annotations

import logging
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.db import transaction
from django.utils import timezone

from permapress_api.auto_publish.constants import PUBLISH_TASK_HARD_LIMIT
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.grants import session_key_for_publish
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.publish_client import anchor_publish
from permapress_api.auto_publish.turns import first_free
from permapress_api.features import feature_on

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from permapress_api.auto_publish.turns import Busy

logger = logging.getLogger(__name__)

FLAG = "preserved-copy"
# Minutes before each retry; the last repeats until ANCHOR_MAX_TRIES (about a day).
ANCHOR_BACKOFF_MINUTES = (1, 2, 5, 15, 60)
ANCHOR_MAX_TRIES = 24
# A failure that may have come after the attestation went out waits this long, so the
# indexer shows that anchor and the next try returns it instead of sending another.
ANCHOR_SENT_MIN_WAIT_MINUTES = 5
ANCHOR_SWEEP_BATCH = 50
ANCHOR_SWEEP_MINUTES = 5
ANCHOR_SWEEP_TASK_NAME = "auto_publish.sweep_anchors"
# feed-publish's code for an anchor that stopped after paying for uploads; its last step
# may have been the attestation.
INTERRUPTED = "ARCHIVE_ANCHOR_INTERRUPTED"
# feed-publish's code for an anchor the key signer refused because the key's or the
# environment's spending budget for this clock hour is spent (permapress 0319). The
# budget resets with the hour, so the next try waits for it.
SIGNER_BUDGET = "KEY_SIGNER_BUDGET"

# How long a claim holds a run: anchor_feed_item's hard limit, plus a margin.
ANCHOR_CLAIM_SECONDS = PUBLISH_TASK_HARD_LIMIT + 60

Status = FeedItemRun.AnchorStatus


def mark_pending(run: FeedItemRun) -> None:
    """After a seal: queue the run's anchor, when the preserved-copy flag is on."""
    if not feature_on(FLAG):
        return
    run.anchor_status = Status.PENDING
    run.anchor_next_at = timezone.now()
    run.anchor_tries = 0
    run.anchor_error = ""
    run.anchor_resume = None
    run.save(
        update_fields=[
            "anchor_status",
            "anchor_next_at",
            "anchor_tries",
            "anchor_error",
            "anchor_resume",
        ],
    )
    from permapress_api.auto_publish.tasks import anchor_feed_item  # noqa: PLC0415

    run_id = run.pk
    transaction.on_commit(lambda: anchor_feed_item.delay(run_id))


def claim(run_id: int, now: datetime) -> bool:
    """
    Take a due pending run for one try. A nudge and a sweep can both queue it; only
    the first claim sends, and the run isn't due again until the try's hard limit has
    passed.
    """
    return bool(
        FeedItemRun.objects.filter(
            pk=run_id,
            anchor_status=Status.PENDING,
            anchor_next_at__lte=now,
        ).update(anchor_next_at=now + timedelta(seconds=ANCHOR_CLAIM_SECONDS)),
    )


def _due(now: datetime) -> QuerySet[FeedItemRun]:
    """Pending runs on this chain that are due, longest overdue first."""
    return FeedItemRun.objects.filter(
        anchor_status=Status.PENDING,
        anchor_next_at__lte=now,
        pipeline__chain_id=current_chain_id(),
    ).order_by("anchor_next_at", "pk")


def due_run_ids(now: datetime, limit: int = ANCHOR_SWEEP_BATCH) -> list[int]:
    return list(_due(now).values_list("pk", flat=True)[:limit])


def next_due(now: datetime, busy: Busy) -> FeedItemRun | None:
    """The run whose preserved copy goes next: the longest overdue that may start."""
    return first_free(_due(now).select_related("pipeline"), busy)


def requeue(runs: QuerySet[FeedItemRun]) -> int:
    """Admin: try stopped and given-up anchors again from the start of the backoff."""
    return runs.filter(anchor_status__in=[Status.STOPPED, Status.GAVE_UP]).update(
        anchor_status=Status.PENDING,
        anchor_tries=0,
        anchor_next_at=timezone.now(),
        anchor_error="",
    )


_FIELDS = [
    "anchor_status",
    "anchor_uid",
    "anchor_error",
    "anchor_tries",
    "anchor_next_at",
    "anchor_resume",
]


def _stop(run: FeedItemRun, reason: str) -> None:
    logger.info("run %s: anchor stopped (%s)", run.pk, reason)
    run.anchor_status = Status.STOPPED
    run.anchor_error = reason
    run.anchor_next_at = None
    run.save(update_fields=_FIELDS)


def _next_clock_hour(now: datetime) -> datetime:
    return now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)


def _retry(
    run: FeedItemRun,
    error: str,
    *,
    may_have_sent: bool = False,
    resume: dict[str, Any] | None = None,
    not_before: datetime | None = None,
) -> None:
    run.anchor_tries += 1
    run.anchor_error = error[:2000]
    if resume is not None:
        run.anchor_resume = resume
    if run.anchor_tries >= ANCHOR_MAX_TRIES:
        logger.warning(
            "run %s: anchor gave up after %s tries",
            run.pk,
            run.anchor_tries,
        )
        run.anchor_status = Status.GAVE_UP
        run.anchor_next_at = None
    else:
        index = min(run.anchor_tries, len(ANCHOR_BACKOFF_MINUTES)) - 1
        minutes = ANCHOR_BACKOFF_MINUTES[index]
        if may_have_sent:
            minutes = max(minutes, ANCHOR_SENT_MIN_WAIT_MINUTES)
        run.anchor_next_at = timezone.now() + timedelta(minutes=minutes)
        if not_before is not None:
            run.anchor_next_at = max(run.anchor_next_at, not_before)
    run.save(update_fields=_FIELDS)


def anchor_run(run_id: int) -> None:
    """One try at a run's anchor, if it is due and nobody else has claimed it."""
    if claim(run_id, timezone.now()):
        anchor_claimed(run_id)


def anchor_claimed(run_id: int) -> None:  # noqa: PLR0911
    """One try at the anchor of a run this worker has claimed."""
    run = FeedItemRun.objects.select_related("pipeline").get(pk=run_id)
    if run.pipeline.chain_id != current_chain_id():
        # Queued under another chain's config: this server can't anchor it (0156).
        _stop(run, "other_chain")
        return
    if not run.seed_uid or run.nonce_from_block is None or not run.nonce_sender:
        _stop(run, "no_publish")
        return
    grant = get_grant_for_wallet(run.pipeline.wallet_address)
    if not is_grant_active(grant):
        # Paused, renewing or expired: a renewed grant for the same account can still
        # anchor, so this waits rather than stops.
        _retry(run, "grant_inactive")
        return
    assert grant is not None
    if grant.managed_address.lower() != run.nonce_sender.lower():
        # Only the Version's attester may anchor it, and this key can't send as it.
        _stop(run, "attester_changed")
        return
    try:
        answer = anchor_publish(
            seed_uid=run.seed_uid,
            managed_address=grant.managed_address,
            session_key=session_key_for_publish(grant),
            nonce_key=run.nonce_key,
            from_block=run.nonce_from_block,
            executor_address=grant.executor_address,
            resume_from=run.anchor_resume,
            anchor_try=run.anchor_tries + 1,
        )
    except Exception as exc:
        # A timeout or a 5xx may come after the attestation was sent.
        logger.exception("anchor failed for run %s", run_id)
        _retry(run, str(exc) or type(exc).__name__, may_have_sent=True)
        return

    outcome = answer["outcome"]
    if outcome == "anchored":
        run.anchor_status = Status.ANCHORED
        run.anchor_uid = answer["anchorUid"]
        run.anchor_error = ""
        run.anchor_next_at = None
        run.anchor_resume = None
        run.save(update_fields=_FIELDS)
        return
    if outcome == "stopped":
        # signer_refused: the key signer's policy refused the anchor's UserOp for a rule
        # a later try can't change. Its alarm has gone to support; admin's requeue
        # tries again once the cause is fixed.
        if answer.get("reason") == "signer_refused":
            logger.warning(
                "run %s: the key signer refused the anchor (%s)",
                run.pk,
                answer.get("rule"),
            )
        _stop(run, str(answer.get("reason") or "stopped"))
        return
    code = str(answer.get("code") or "retry")
    resume = answer.get("resume")
    _retry(
        run,
        code,
        may_have_sent=code == INTERRUPTED,
        resume=resume if isinstance(resume, dict) else None,
        not_before=_next_clock_hour(timezone.now()) if code == SIGNER_BUDGET else None,
    )
