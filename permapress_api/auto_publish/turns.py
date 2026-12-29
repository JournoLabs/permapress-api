"""Turns to send: who may publish now, and what goes next.

A worker sends from an account only while it holds a turn, a ``PublishTurn`` row. At
most ``PUBLISH_TURNS`` are open at once: one per account, ``PAYER_TURNS`` per payer and
one for a large post. An update (permapress 0269) takes a turn alone. ``take`` picks the
oldest work those limits allow, under one Postgres lock, so two workers never count the
same free turn. A turn whose worker died expires when its run counts as stranded
(``run_claims.run_window``).
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.db import connection
from django.db import transaction
from django.db.models.functions import Lower
from django.utils import timezone

from permapress_api.auto_publish.models import PublishTurn
from permapress_api.auto_publish.run_claims import claim_publish
from permapress_api.auto_publish.run_claims import run_window

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable
    from datetime import datetime
    from uuid import UUID

    from django.db.models import QuerySet

    from permapress_api.auto_publish.item_updates import UpdateClaim
    from permapress_api.auto_publish.models import FeedItemRun
    from permapress_api.auto_publish.models import FeedPipeline
    from permapress_api.auto_publish.run_claims import Claim

PAYER_TURNS = 2
# The advisory lock every pick takes. Any constant no other code locks on.
LOCK_KEY = 7_481_093


@dataclass(frozen=True)
class Busy:
    """What may not start now."""

    accounts: frozenset[str]
    # Those already at PAYER_TURNS.
    payers: frozenset[str]
    large: bool
    # Runs whose claim was refused during this pick.
    runs: frozenset[int] = frozenset()


NOTHING_BUSY = Busy(accounts=frozenset(), payers=frozenset(), large=False)


@dataclass(frozen=True)
class Work:
    kind: str
    # Its age in the line: the oldest goes first.
    since: datetime
    account: str
    payer: str
    large: bool
    run_id: int | None
    # Falsy when someone else took it.
    claim: Callable[[], Any]
    # Does the work, given what ``claim`` returned.
    send: Callable[[Any], None]
    # Runs only while no other turn is open.
    exclusive: bool = False


@dataclass(frozen=True)
class Turn:
    token: UUID
    work: Work
    claimed: Any

    def release(self) -> None:
        """End this turn. If it expired and the account was taken again, that stays."""
        PublishTurn.objects.filter(token=self.token).delete()


def account_of(pipeline: FeedPipeline) -> str:
    """The account a pipeline sends from. Its wallet has one grant, so one account."""
    return pipeline.wallet_address.lower()


def payer_of(pipeline: FeedPipeline) -> str:
    """Who pays for a pipeline's sends: its own account."""
    return pipeline.wallet_address.lower()


def first_free(runs: QuerySet[Any], busy: Busy) -> Any:
    """The first of ``runs``, in their order, that ``busy`` lets start."""
    free = (
        runs.annotate(account=Lower("pipeline__wallet_address"))
        .exclude(pk__in=busy.runs)
        # Megabytes each, and the pick needs neither.
        .defer("property_bag", "raw_item")
    )
    if busy.large:
        free = free.filter(large=False)
    accounts = set(busy.accounts)
    while True:
        run = free.exclude(account__in=accounts).first()
        if run is None or payer_of(run.pipeline) not in busy.payers:
            return run
        accounts.add(account_of(run.pipeline))


def _send_post(run_id: int, claim: Claim) -> None:
    from permapress_api.auto_publish.services import publish_claimed  # noqa: PLC0415

    publish_claimed(run_id, claim)


def _next_post(now: datetime, busy: Busy) -> Work | None:
    from permapress_api.auto_publish.run_sweep import next_queued  # noqa: PLC0415

    run = next_queued(now, busy)
    if run is None:
        return None
    return _work(
        "post",
        run,
        since=run.moved_at,  # type: ignore[attr-defined]
        claim=partial(claim_publish, run.pk),
        send=partial(_send_post, run.pk),
    )


def _send_copy(run_id: int, _claimed: bool) -> None:  # noqa: FBT001
    from permapress_api.auto_publish import anchors  # noqa: PLC0415

    anchors.anchor_claimed(run_id)


def _next_copy(now: datetime, busy: Busy) -> Work | None:
    from permapress_api.auto_publish import anchors  # noqa: PLC0415
    from permapress_api.features import feature_on  # noqa: PLC0415

    # As sweep_anchors: with the flag off, a pending copy waits.
    if not feature_on(anchors.FLAG):
        return None
    run = anchors.next_due(now, busy)
    if run is None:
        return None
    assert run.anchor_next_at is not None
    return _work(
        "anchor",
        run,
        since=run.anchor_next_at,
        claim=partial(anchors.claim, run.pk, now),
        send=partial(_send_copy, run.pk),
    )


def _send_update(update_id: int, claim: UpdateClaim) -> None:
    from permapress_api.auto_publish.item_updates import publish_claimed_update  # noqa: PLC0415

    publish_claimed_update(update_id, claim)


def _next_update(now: datetime, busy: Busy) -> Work | None:
    from permapress_api.auto_publish import item_updates  # noqa: PLC0415

    update = item_updates.next_update(now, busy)
    if update is None:
        return None
    assert update.queued_at is not None
    return _work(
        "update",
        update.run,
        since=update.queued_at,
        claim=partial(item_updates.claim_update, update.pk),
        send=partial(_send_update, update.pk),
        # feed-publish's owned address is process-wide while it sends one, and a post
        # another account made meanwhile would get it as its publisher.
        exclusive=True,
    )


def _work(  # noqa: PLR0913
    kind: str,
    run: FeedItemRun,
    *,
    since: datetime,
    claim: Callable[[], Any],
    send: Callable[[Any], None],
    exclusive: bool = False,
) -> Work:
    return Work(
        kind=kind,
        since=since,
        account=account_of(run.pipeline),
        payer=payer_of(run.pipeline),
        large=run.large,
        run_id=run.pk,
        claim=claim,
        send=send,
        exclusive=exclusive,
    )


# Posts, preserved copies, then updates. Each gives its oldest work that may start.
LINES: tuple[Callable[[datetime, Busy], Work | None], ...] = (
    _next_post,
    _next_copy,
    _next_update,
)


def _lock() -> None:
    """Wait for any other pick to commit. Held until this transaction ends."""
    # SQLite, which most tests run on, has no advisory locks.
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])


def _live(now: datetime) -> list[PublishTurn]:
    return list(PublishTurn.objects.filter(expires_at__gt=now))


def _busy_from(live: Iterable[PublishTurn], refused: Iterable[int]) -> Busy:
    payers = Counter(turn.payer for turn in live)
    return Busy(
        accounts=frozenset(turn.account for turn in live),
        payers=frozenset(p for p, count in payers.items() if count >= PAYER_TURNS),
        large=any(turn.large for turn in live),
        runs=frozenset(refused),
    )


def _free(live: list[PublishTurn]) -> int:
    if any(turn.exclusive for turn in live):
        return 0
    return max(0, settings.PUBLISH_TURNS - len(live))


def _pick(
    now: datetime,
    live: list[PublishTurn],
    refused: Iterable[int] = (),
) -> Work | None:
    """The oldest work that may start beside the ``live`` turns."""
    if not _free(live):
        return None
    busy = _busy_from(live, refused)
    works = [work for line in LINES if (work := line(now, busy))]
    work = min(works, key=lambda w: w.since, default=None)
    if work is not None and work.exclusive and live:
        # It waits for the rest to end, and nothing younger passes it.
        return None
    return work


def _turn_for(work: Work, now: datetime) -> PublishTurn:
    return PublishTurn(
        account=work.account,
        payer=work.payer,
        kind=work.kind,
        large=work.large,
        exclusive=work.exclusive,
        run_id=work.run_id,
        taken_at=now,
        expires_at=now + run_window(),
    )


def take(now: datetime) -> Turn | None:
    """
    Take a turn for the oldest work that may start, or None when there is none. The
    claim on the work and the turn's row commit together. ``durable``: inside another
    transaction the lock would be held until that one ended.
    """
    with transaction.atomic(durable=True):
        _lock()
        PublishTurn.objects.filter(expires_at__lte=now).delete()
        live = _live(now)
        refused: set[int] = set()
        while (work := _pick(now, live, refused)) is not None:
            claimed = work.claim()
            if claimed:
                row = _turn_for(work, now)
                row.save()
                return Turn(token=row.token, work=work, claimed=claimed)
            if work.run_id is None or work.run_id in refused:
                # The line can't pass over it, so asking again would never end.
                return None
            refused.add(work.run_id)
    return None


def free_turns(now: datetime) -> int:
    """How many turns could be taken now. 0 while an exclusive one is open."""
    return _free(_live(now))


def wake() -> int:
    """
    Send a message for each piece of work that may start now, and return how many.

    It takes no lock and claims nothing: each message's worker picks for itself. If
    another worker takes a turn meanwhile, the message left over finds nothing to take.
    """
    from permapress_api.auto_publish.run_sweep import REQUEUE_EXPIRES_S  # noqa: PLC0415
    from permapress_api.auto_publish.tasks import publish_feed_item  # noqa: PLC0415

    now = timezone.now()
    live = _live(now)
    sent = 0
    while (work := _pick(now, live)) is not None:
        publish_feed_item.apply_async(args=[work.run_id], expires=REQUEUE_EXPIRES_S)
        sent += 1
        # Count it as taken, so the next pick keeps to the limits.
        live.append(_turn_for(work, now))
    return sent
