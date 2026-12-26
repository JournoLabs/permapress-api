"""The Re-publish queue: one approved post at a time, after every live feed run.

Beat runs ``tick`` every 30 s. It starts nothing while a feed run waits to publish or
another Re-publish run is on its way, so a back catalogue never holds up what a feed
brings in. Across Re-publishes the one that started a post least recently goes next;
within one, the oldest batch, then the post's own date, oldest first.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db import IntegrityError
from django.db import transaction
from django.db.models import F
from django.db.models import Q
from django.utils import timezone

from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.notifications import schedule_republish_email
from permapress_api.auto_publish.services import IN_FLIGHT_GRACE_SECONDS
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import item_title_for
from permapress_api.auto_publish.services import moved_recently
from permapress_api.auto_publish.services import turn_off_for_ended_subscription
from permapress_api.auto_publish.site_migration.control import pause
from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item
from permapress_api.auto_publish.site_migration.inspect import run_index
from permapress_api.auto_publish.site_migration.runs import FEED_WAITING
from permapress_api.auto_publish.site_migration.runs import feed_waiting
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.site_migration.urls import in_scope
from permapress_api.billing.entitlement import subscription_has_ended
from permapress_api.billing.entitlement import wallet_is_premium

if TYPE_CHECKING:
    from permapress_api.auto_publish.models import FeedPipeline

logger = logging.getLogger(__name__)

__all__ = ["IN_FLIGHT_GRACE_SECONDS", "tick"]

MIGRATION_QUEUE_TASK_NAME = "feed-migration-queue"
TICK_SECONDS = 30
LOCK_KEY = "migration:ticker"
LOCK_S = 60

Status = FeedItemRun.Status
State = MigrationCandidate.State
Reason = MigrationCandidate.Reason

REPUBLISH_ON_ITS_WAY = (
    Status.DETECTED,
    Status.MAPPED,
    Status.AWAITING_SIGNER,
    Status.PUBLISHING,
)
# Stages that attest nothing: a run a dead worker left here can fail and start clean.
NOT_ATTESTING = (Status.DETECTED, Status.MAPPED)
STALLED = (
    "PermaPress stopped while publishing this post. Nothing was attested, so trying "
    "again starts clean."
)
# A run in any other status holds its post: neither side starts a second run for it,
# except a held or failed run of a cancelled Re-publish, which Try again refuses.
NOT_HOLDING = (Status.SKIPPED, Status.TESTED)
CANNOT_RETRY = Q(
    migration__status=Migration.Status.CANCELLED,
    status__in=(Status.HELD, Status.FAILED),
)


def run_holds(run: FeedItemRun) -> bool:
    """The run is sealed, on its way, or can still be tried again."""
    if run.status in NOT_HOLDING:
        return False
    return not (
        run.status in (Status.HELD, Status.FAILED)
        and run.migration_id is not None
        and run.migration is not None
        and run.migration.status == Migration.Status.CANCELLED
    )


def queue_busy() -> bool:
    """A feed run waits to publish, or a Re-publish run is on its way, on this chain."""
    chain_id = current_chain_id()
    if feed_waiting(chain_id):
        return True
    republishing = FeedItemRun.objects.filter(
        pipeline__chain_id=chain_id,
        migration__isnull=False,
        status__in=REPUBLISH_ON_ITS_WAY,
    )
    return moved_recently(republishing).exists()


def _holding_runs(migration: Migration) -> dict[str, FeedItemRun]:
    """Canonical URL → a run that holds that post, on the wallet's pipelines."""
    return run_index(
        migration,
        statuses=[s for s in Status.values if s not in NOT_HOLDING],
        exclude=CANNOT_RETRY,
    )


def _mark_duplicate(candidate: MigrationCandidate, run: FeedItemRun) -> None:
    candidate.state = State.EXCLUDED
    candidate.excluded_reason = Reason.DUPLICATE
    candidate.duplicate_of_run = run
    candidate.save(update_fields=["state", "excluded_reason", "duplicate_of_run"])


def start_candidate(
    migration: Migration,
    candidate: MigrationCandidate,
) -> FeedItemRun | None:
    """Start the post as a run, unless a run holds it already: then a duplicate."""
    pipeline = migration.pipeline
    if pipeline is None:
        return None
    holder = _holding_runs(migration).get(candidate.canonical_url)
    if holder is not None:
        _mark_duplicate(candidate, holder)
        return None
    candidate.migration = migration
    raw = candidate_raw_item(candidate)
    key = item_key_for(raw)
    try:
        with transaction.atomic():
            run = FeedItemRun.objects.create(
                pipeline=pipeline,
                migration=migration,
                item_key=key,
                item_title=item_title_for(raw),
                raw_item=raw,
                status=Status.DETECTED,
            )
    except IntegrityError:
        collided = (
            FeedItemRun.objects.select_for_update()
            .select_related("migration")
            .filter(pipeline=pipeline, item_key=key)
            .first()
        )
        if collided is None:
            return None
        if run_holds(collided) or collided.needs_check:
            _mark_duplicate(candidate, collided)
            return None
        # A run that will never seal (skipped, or its Re-publish cancelled) holds the
        # key: this post takes it over. It keeps its nonce key and try, so map_run asks
        # the chain what an earlier try landed before publishing again. A cancelled
        # Re-publish's candidate lets go of it (one run per candidate).
        MigrationCandidate.objects.filter(run=collided).update(run=None)
        run = collided
        run.migration = migration
        run.item_title = item_title_for(raw)
        run.raw_item = raw
        run.status = Status.DETECTED
        run.error = ""
        run.held_author = ""
        run.property_bag = None
        run.save(
            update_fields=[
                "migration",
                "item_title",
                "raw_item",
                "status",
                "error",
                "held_author",
                "property_bag",
            ],
        )
    now = timezone.now()
    candidate.state = State.QUEUED
    candidate.run = run
    candidate.save(update_fields=["state", "run"])
    Migration.objects.filter(pk=migration.pk).update(last_started_at=now)
    migration.last_started_at = now
    from permapress_api.auto_publish.tasks import map_feed_item  # noqa: PLC0415

    transaction.on_commit(lambda: map_feed_item.delay(run.pk))
    return run


def finish_if_done(migration: Migration) -> bool:
    """``done`` once nothing is approved and no Re-publish run is on its way.

    Held and failed runs don't keep it open: they wait in Needs you. Under the row
    lock, so an approval committing now can't be marked done with its posts waiting.
    """
    with transaction.atomic():
        locked = (
            Migration.objects.select_for_update()
            .filter(pk=migration.pk, status=Migration.Status.RUNNING)
            .first()
        )
        if locked is None:
            return False
        if locked.candidates.filter(state=State.APPROVED).exists():
            return False
        on_its_way = FeedItemRun.objects.filter(migration=locked)
        # A run before the publish that a dead worker left stops holding it open; one
        # that may have sealed holds it until 0263's check settles it.
        if (
            moved_recently(on_its_way.filter(status__in=NOT_ATTESTING)).exists()
            or on_its_way.filter(status__in=FEED_WAITING).exists()
        ):
            return False
        locked.status = Migration.Status.DONE
        locked.finished_at = timezone.now()
        locked.save(update_fields=["status", "finished_at", "updated_at"])
        schedule_republish_email(locked.pk, "finished")
        migration.status = locked.status
        migration.finished_at = locked.finished_at
        return True


def settle_stalled(migration: Migration) -> int:
    """Fail the Re-publish's runs a dead worker left before the publish.

    Only ``detected`` and ``mapped``: they attest nothing, so Try again starts clean.
    A run past the window in ``awaiting_signer`` or ``publishing`` may have sealed and
    is left to 0263's check. The count failed.
    """
    runs = FeedItemRun.objects.filter(migration=migration, status__in=NOT_ATTESTING)
    fresh = moved_recently(runs).values("pk")
    return runs.exclude(pk__in=fresh).update(status=Status.FAILED, error=STALLED)


def _may_start(migration: Migration) -> bool:
    """False when the Re-publish can't start a post now; pauses it when it must."""
    wallet = migration.wallet_address
    if not wallet_is_premium(wallet):
        if subscription_has_ended(wallet):
            # As the webhook does: feeds off, Re-publishes paused, one email (0222).
            turn_off_for_ended_subscription(wallet)
        # past_due: wait, as the poll does for a feed.
        return False
    if not is_grant_active(get_grant_for_wallet(wallet)):
        with transaction.atomic():
            if pause(migration, Migration.PausedReason.GRANT_INACTIVE):
                schedule_republish_email(migration.pk, "paused")
        return False
    return True


def _next_run(migration: Migration) -> FeedItemRun | None:
    ids = list(
        migration.candidates.filter(state=State.APPROVED, approval__isnull=False)
        .order_by(
            "approval__created_at",
            F("date_published").asc(nulls_last=True),
            "pk",
        )
        .values_list("pk", flat=True),
    )
    for pk in ids:
        with transaction.atomic():
            # The Re-publish's row lock, then the post's: pause, cancel and approve
            # take the first, so none of them lands between this check and the start.
            if not (
                Migration.objects.select_for_update()
                .filter(pk=migration.pk, status=Migration.Status.RUNNING)
                .exists()
            ):
                return None
            candidate = (
                MigrationCandidate.objects.select_for_update()
                .filter(pk=pk, state=State.APPROVED)
                .first()
            )
            if candidate is None:
                continue
            run = start_candidate(migration, candidate)
        if run is not None:
            return run
    return None


def tick() -> int | None:
    """Start at most one Re-publish post. The run id, or None."""
    if not cache.add(LOCK_KEY, 1, timeout=LOCK_S):
        return None
    try:
        return _tick()
    finally:
        cache.delete(LOCK_KEY)


def _tick() -> int | None:
    running = (
        Migration.objects.on_this_chain()
        .filter(status=Migration.Status.RUNNING, dry_run=False)
        .select_related("pipeline")
    )
    try:
        if queue_busy():
            return None
        waiting = running.filter(
            candidates__state=State.APPROVED,
            candidates__approval__isnull=False,
        ).distinct()
        for migration in waiting.order_by(
            F("last_started_at").asc(nulls_first=True),
            "pk",
        ):
            if not _may_start(migration):
                continue
            run = _next_run(migration)
            if run is not None:
                return run.pk
        return None
    finally:
        for migration in running.all():
            settle_stalled(migration)
            finish_if_done(migration)


def migrated_urls(pipeline: FeedPipeline) -> list[tuple[str, set[str]]]:
    """Each Re-publish's scope and the posts a run of it holds, for the feed's poll."""
    out = []
    migrations = Migration.objects.filter(
        wallet_address=pipeline.wallet_address,
        chain_id=pipeline.chain_id,
        publication_seed_uid=pipeline.publication_seed_uid,
    )
    for migration in migrations:
        holding = migration.candidates.filter(run__isnull=False).exclude(
            run__status__in=NOT_HOLDING,
        )
        if migration.status == Migration.Status.CANCELLED:
            holding = holding.exclude(run__status__in=(Status.HELD, Status.FAILED))
        urls = set(holding.values_list("canonical_url", flat=True))
        if urls:
            out.append((migration.scope, urls))
    return out


def held_by_republish(item: dict, migrated: list[tuple[str, set[str]]]) -> bool:
    """The feed item is a post a Re-publish run holds: the feed leaves it."""
    links = [str(item.get("link") or "")]
    guid = item.get("guid")
    if isinstance(guid, str) and guid.startswith(("http://", "https://")):
        links.append(guid)
    for scope, urls in migrated:
        for link in links:
            if link and in_scope(link, scope) and canonicalize(link, scope) in urls:
                return True
    return False
