"""A worker's claim on a run: it owns the run only while the claim holds.

A claim is one conditional update that sets the run's status and a time. Every later
write by that worker needs both unchanged, so a worker that lost its run (a sweep took
it for dead, the author tried again) writes nothing over what happened since. Each
check is one ``UPDATE``, which Postgres evaluates again against the locked row.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.db.models.functions import Coalesce
from django.db.models.functions import Greatest
from django.utils import timezone

from permapress_api.auto_publish.constants import PUBLISH_TASK_HARD_LIMIT
from permapress_api.auto_publish.constants import PUBLISH_TIMEOUT_SECONDS
from permapress_api.auto_publish.models import FeedItemRun

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

Status = FeedItemRun.Status

# The time each kind of claim stamps.
CLAIMED_AT = {Status.MAPPED: "queued_at", Status.PUBLISHING: "publishing_at"}

# Past FEED_PUBLISH_TIMEOUT_SECONDS plus this, no task can still be working on a run:
# the publish task's hard limit has passed, plus 60 s for the mapping before it.
IN_FLIGHT_GRACE_SECONDS = PUBLISH_TASK_HARD_LIMIT - PUBLISH_TIMEOUT_SECONDS + 60


def with_moved_at(qs: QuerySet[FeedItemRun]) -> QuerySet[Any]:
    """``moved_at``: when each run was last queued or claimed."""
    return qs.annotate(
        moved_at=Greatest(
            Coalesce("queued_at", "created_at"),
            Coalesce("publishing_at", "created_at"),
        ),
    )


def run_window() -> timedelta:
    """How long a run may go without moving before no worker can still be on it."""
    return timedelta(
        seconds=float(settings.FEED_PUBLISH_TIMEOUT_SECONDS) + IN_FLIGHT_GRACE_SECONDS,
    )


def window_start(now: datetime) -> datetime:
    return now - run_window()


def moved_recently(qs: QuerySet[FeedItemRun]) -> QuerySet[FeedItemRun]:
    """The runs that queued or were claimed inside the publish timeout and its grace. A
    run a dead worker left behind drops out once that has passed (0263)."""
    return with_moved_at(qs).filter(moved_at__gte=window_start(timezone.now()))


def stranded(qs: QuerySet[FeedItemRun], now: datetime) -> QuerySet[Any]:
    """The runs past that window, which no worker can still be on."""
    return with_moved_at(qs).filter(moved_at__lt=window_start(now))


def as_read(run: FeedItemRun) -> QuerySet[FeedItemRun]:
    """The run while nothing has queued, claimed or settled it since it was read."""
    return FeedItemRun.objects.filter(
        pk=run.pk,
        status=run.status,
        queued_at=run.queued_at,
        publishing_at=run.publishing_at,
    )


@dataclass(frozen=True)
class Claim:
    run_id: int
    status: str
    at: datetime

    def rows(self) -> QuerySet[FeedItemRun]:
        """The run while this claim holds, else nothing."""
        return FeedItemRun.objects.filter(
            pk=self.run_id,
            status=self.status,
            **{CLAIMED_AT[Status(self.status)]: self.at},
        )

    def held(self) -> bool:
        return self.rows().exists()

    def write(self, run: FeedItemRun, **fields: Any) -> bool:
        """Save ``fields`` if the claim holds. False when it was lost: stop there."""
        if not self.rows().update(**fields):
            return False
        for name, value in fields.items():
            setattr(run, name, value)
        return True


def _claim(run_id: int, before: str, after: Status) -> Claim | None:
    at = timezone.now()
    claimed = FeedItemRun.objects.filter(pk=run_id, status=before).update(
        status=after,
        **{CLAIMED_AT[after]: at},
    )
    return Claim(run_id, after, at) if claimed else None


def claim_mapping(run_id: int) -> Claim | None:
    """Take a ``detected`` run to map. ``mapped`` means a worker is mapping it."""
    return _claim(run_id, Status.DETECTED, Status.MAPPED)


def claim_publish(run_id: int) -> Claim | None:
    """Take a queued run to publish: Cancel and this can't both win (0248)."""
    return _claim(run_id, Status.AWAITING_SIGNER, Status.PUBLISHING)


def claim_settle(run_id: int, now: datetime) -> Claim | None:
    """
    Take a stranded ``publishing`` run from its worker, to ask the chain about it. The
    worker's own claim ends here, so one that wakes later sends nothing. If this one
    dies too, the run is stranded again after another window.
    """
    publishing = FeedItemRun.objects.filter(pk=run_id, status=Status.PUBLISHING)
    claimed = stranded(publishing, now).update(publishing_at=now)
    return Claim(run_id, Status.PUBLISHING, now) if claimed else None
