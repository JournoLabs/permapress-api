"""The Re-publish queue: one post at a time, after every live feed, never twice."""

from __future__ import annotations

from datetime import datetime
from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.notifications import preference_for
from permapress_api.auto_publish.notifications import republish_email_context
from permapress_api.auto_publish.run_claims import IN_FLIGHT_GRACE_SECONDS
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.site_migration import ticker
from permapress_api.auto_publish.site_migration.views import progress
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.models import Subscription
from permapress_api.users.management.commands.deploy_setup import SETUP_COMMANDS

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
MAP = "permapress_api.auto_publish.tasks.map_feed_item.delay"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture(autouse=True)
def mapped():
    with mock.patch(MAP) as delay:
        yield delay


def premium(wallet: str, status: str = "active"):
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id=f"cus_{wallet[-4:]}",
        status=status,
    )


@pytest.fixture
def m(ready_migration):
    premium(MIGRATION_WALLET)
    make_grant(MIGRATION_WALLET)
    return ready_migration


def cand(m, slug) -> MigrationCandidate:
    host = m.scope.split("/")[2]
    return m.candidates.get(canonical_url=f"https://{host}/{slug}")


def approve(m, *slugs, at: datetime | None = None) -> MigrationApproval:
    cands = [cand(m, s) for s in slugs]
    a = MigrationApproval.objects.create(
        migration=m,
        list_hash=f"{m.pk}-{len(MigrationApproval.objects.all())}".ljust(64, "0"),
        candidate_ids=[c.pk for c in cands],
        message="signed",
        signer=m.wallet_address,
        issued_at=timezone.now(),
    )
    if at is not None:
        MigrationApproval.objects.filter(pk=a.pk).update(created_at=at)
    MigrationCandidate.objects.filter(pk__in=[c.pk for c in cands]).update(
        state=State.APPROVED,
        approval=a,
    )
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.RUNNING)
    m.refresh_from_db()
    return a


def feed_run(m, status=Status.AWAITING_SIGNER, link="https://ghost.test/live/", **kw):
    return FeedItemRun.objects.create(
        pipeline=m.pipeline,
        item_key=kw.pop("item_key", link),
        raw_item={"link": link},
        status=status,
        queued_at=kw.pop("queued_at", timezone.now()),
        **kw,
    )


def started(run_id) -> MigrationCandidate:
    return MigrationCandidate.objects.get(run_id=run_id)


def test_a_queued_feed_run_holds_the_ticker(m, mapped):
    approve(m, "post-1")
    feed_run(m)
    assert ticker.queue_busy()
    assert ticker.tick() is None
    assert cand(m, "post-1").state == State.APPROVED
    mapped.assert_not_called()


def test_a_held_or_failed_feed_run_does_not_hold_it(m):
    approve(m, "post-1")
    feed_run(m, status=Status.HELD)
    feed_run(m, status=Status.FAILED, link="https://ghost.test/x/")
    assert not ticker.queue_busy()


def test_a_republish_run_in_flight_holds_every_republish(m, other_ready_migration):
    premium(OTHER_MIGRATION_WALLET)
    make_grant(OTHER_MIGRATION_WALLET)
    approve(m, "post-1", "post-2")
    approve(other_ready_migration, "post-1")
    with mock.patch.object(ticker.transaction, "on_commit", lambda f: f()):
        first = ticker.tick()
    assert first is not None
    assert ticker.queue_busy()
    assert ticker.tick() is None
    FeedItemRun.objects.filter(pk=first).update(status=Status.HELD)
    assert not ticker.queue_busy()


def test_a_run_a_dead_worker_left_stops_holding_after_the_window(m, settings):
    settings.FEED_PUBLISH_TIMEOUT_SECONDS = 60
    approve(m, "post-1")
    stale = timezone.now() - timedelta(seconds=60 + IN_FLIGHT_GRACE_SECONDS + 5)
    run = feed_run(m, status=Status.PUBLISHING, queued_at=stale)
    FeedItemRun.objects.filter(pk=run.pk).update(
        publishing_at=stale,
        created_at=stale,
    )
    rerun = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key="https://ghost.test/old",
        status=Status.DETECTED,
    )
    FeedItemRun.objects.filter(pk=rerun.pk).update(created_at=stale)
    assert not ticker.queue_busy()
    assert progress(m)["feedAhead"] is False
    assert ticker.tick() is not None


def test_the_least_recently_started_republish_goes_next(m, other_ready_migration):
    premium(OTHER_MIGRATION_WALLET)
    make_grant(OTHER_MIGRATION_WALLET)
    approve(m, "post-1", "post-2")
    approve(other_ready_migration, "post-1")
    Migration.objects.filter(pk=m.pk).update(last_started_at=timezone.now())
    run_id = ticker.tick()
    assert started(run_id).migration_id == other_ready_migration.pk
    other_ready_migration.refresh_from_db()
    assert other_ready_migration.last_started_at is not None


def test_within_a_republish_the_oldest_post_of_the_oldest_batch_goes_first(m):
    approve(m, "post-4", "undated", at=timezone.now() - timedelta(hours=2))
    approve(m, "post-1", at=timezone.now() - timedelta(hours=1))
    order = []
    for _ in range(4):
        run_id = ticker.tick()
        if run_id is None:
            break
        order.append(started(run_id).canonical_url.rsplit("/", 1)[1])
        FeedItemRun.objects.filter(pk=run_id).update(status=Status.SEALED)
    assert order == ["post-4", "undated", "post-1"]


def test_only_candidates_an_approval_names_are_started(m):
    approve(m, "post-1")
    MigrationCandidate.objects.filter(pk=cand(m, "post-2").pk).update(
        state=State.APPROVED,
    )
    run_id = ticker.tick()
    assert started(run_id).canonical_url == "https://ghost.test/post-1"
    FeedItemRun.objects.filter(pk=run_id).update(status=Status.SEALED)
    assert ticker.tick() is None
    assert cand(m, "post-2").run_id is None


def test_a_started_run_is_the_candidates_and_maps(
    m,
    mapped,
    django_capture_on_commit_callbacks,
):
    approve(m, "post-1")
    with django_capture_on_commit_callbacks(execute=True):
        run_id = ticker.tick()
    run = FeedItemRun.objects.get(pk=run_id)
    assert run.migration_id == m.pk
    assert run.status == Status.DETECTED
    assert run.item_key == "https://ghost.test/post-1"
    assert run.item_title == "Post 1"
    assert run.raw_item["link"] == "https://ghost.test/post-1/"
    c = cand(m, "post-1")
    assert c.state == State.QUEUED
    assert c.run_id == run_id
    mapped.assert_called_once_with(run_id)


def test_a_post_the_feed_sealed_first_becomes_duplicate_and_the_next_starts(m):
    approve(m, "post-1", "post-2")
    sealed = feed_run(m, status=Status.SEALED, link="https://ghost.test/post-1/")
    run_id = ticker.tick()
    assert started(run_id).canonical_url == "https://ghost.test/post-2"
    c = cand(m, "post-1")
    assert c.state == State.EXCLUDED
    assert c.excluded_reason == Reason.DUPLICATE
    assert c.duplicate_of_run_id == sealed.pk


def test_a_held_feed_run_for_the_post_makes_it_a_duplicate(m):
    approve(m, "post-1")
    held = feed_run(m, status=Status.HELD, link="https://ghost.test/post-1")
    assert ticker.tick() is None
    c = cand(m, "post-1")
    assert c.excluded_reason == Reason.DUPLICATE
    assert c.duplicate_of_run_id == held.pk


def test_an_item_key_collision_with_a_skipped_run_reuses_it(m):
    """Final review I2: a run that will never seal doesn't make the post a duplicate."""
    approve(m, "post-1")
    skipped = feed_run(
        m,
        status=Status.SKIPPED,
        link="https://elsewhere.test/a",
        item_key="https://ghost.test/post-1",
        error="Premium lapsed",
    )
    assert ticker.tick() == skipped.pk
    skipped.refresh_from_db()
    assert skipped.status == Status.DETECTED
    assert skipped.migration_id == m.pk
    assert skipped.error == ""
    c = cand(m, "post-1")
    assert c.state == State.QUEUED
    assert c.run_id == skipped.pk


def test_an_item_key_collision_with_a_held_feed_run_marks_the_candidate_duplicate(m):
    approve(m, "post-1")
    held = feed_run(
        m,
        status=Status.HELD,
        link="https://elsewhere.test/a",
        item_key="https://ghost.test/post-1",
    )
    assert ticker.tick() is None
    c = cand(m, "post-1")
    assert c.state == State.EXCLUDED
    assert c.excluded_reason == Reason.DUPLICATE
    assert c.duplicate_of_run_id == held.pk
    assert c.run_id is None


def second_republish(a: Migration, *slugs: str) -> Migration:
    """Another Re-publish of the same site on the same pipeline, its posts inspected."""
    b = Migration.objects.create(
        wallet_address=a.wallet_address,
        publication_seed_uid=a.publication_seed_uid,
        pipeline=a.pipeline,
        source_url=a.source_url,
        scope=a.scope,
        status=Migration.Status.READY,
        linkback_state=a.linkback_state,
        verified_at=a.verified_at,
        verified_by_url=a.verified_by_url,
    )
    for slug in slugs:
        c = cand(a, slug)
        MigrationCandidate.objects.create(
            migration=b,
            url=c.url,
            canonical_url=c.canonical_url,
            discovered_by=c.discovered_by,
            title=c.title,
            date_published=c.date_published,
            author_names=c.author_names,
            access=c.access,
            state=State.INSPECTED,
        )
    return b


def test_a_failed_post_of_a_cancelled_republish_publishes_through_the_next(m):
    approve(m, "post-1")
    first = ticker.tick()
    old = timezone.now() - timedelta(days=2)
    FeedItemRun.objects.filter(pk=first).update(
        status=Status.FAILED,
        error="gone",
        created_at=old,
        queued_at=old,
    )
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.CANCELLED)
    b = second_republish(m, "post-1")
    approve(b, "post-1")
    assert ticker.tick() == first
    run = FeedItemRun.objects.get(pk=first)
    assert run.migration_id == b.pk
    assert run.status == Status.DETECTED
    assert run.queued_at > old
    assert cand(b, "post-1").state == State.QUEUED


def test_a_sealed_post_of_a_cancelled_republish_still_holds_it(m):
    approve(m, "post-1")
    first = ticker.tick()
    FeedItemRun.objects.filter(pk=first).update(status=Status.SEALED)
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.CANCELLED)
    b = second_republish(m, "post-1")
    approve(b, "post-1")
    assert ticker.tick() is None
    c = cand(b, "post-1")
    assert c.excluded_reason == Reason.DUPLICATE
    assert c.duplicate_of_run_id == first


def test_already_published_counts_only_sealed_holders(m):
    feed_run(m, status=Status.SEALED, link="https://ghost.test/post-1/")
    feed_run(m, status=Status.HELD, link="https://ghost.test/post-2/")
    approve(m, "post-1", "post-2")
    assert ticker.tick() is None
    counts = progress(m)
    assert counts["alreadyPublished"] == 1
    assert counts["waitingElsewhere"] == 1
    pref = preference_for(m.wallet_address, "republish")
    sentences = republish_email_context(m, "finished", pref)["sentences"]
    assert "1 was already published." in sentences
    assert any("waiting on another run" in s for s in sentences)
    assert not any("by Auto-publish" in s for s in sentences)


def test_ended_premium_pauses_and_past_due_skips(ready_migration):
    make_grant(MIGRATION_WALLET)
    premium(MIGRATION_WALLET, status="past_due")
    approve(ready_migration, "post-1")
    assert ticker.tick() is None
    ready_migration.refresh_from_db()
    assert ready_migration.status == Migration.Status.RUNNING
    Subscription.objects.update(status="canceled")
    assert ticker.tick() is None
    ready_migration.refresh_from_db()
    assert ready_migration.status == Migration.Status.PAUSED
    assert ready_migration.paused_reason == Migration.PausedReason.PREMIUM_ENDED


def test_an_inactive_grant_pauses(m):
    approve(m, "post-1")
    PublishAutomationGrant.objects.update(status=PublishAutomationGrant.Status.REVOKED)
    assert ticker.tick() is None
    m.refresh_from_db()
    assert m.status == Migration.Status.PAUSED
    assert m.paused_reason == Migration.PausedReason.GRANT_INACTIVE


def test_paused_and_dry_run_republishes_are_not_started(m):
    approve(m, "post-1")
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.PAUSED)
    assert ticker.tick() is None
    Migration.objects.filter(pk=m.pk).update(
        status=Migration.Status.RUNNING,
        dry_run=True,
    )
    assert ticker.tick() is None
    assert cand(m, "post-1").run_id is None


def test_done_when_nothing_is_approved_or_in_flight(m):
    approve(m, "post-1", "post-2")
    first = ticker.tick()
    FeedItemRun.objects.filter(pk=first).update(status=Status.HELD)
    second = ticker.tick()
    assert second is not None
    m.refresh_from_db()
    assert m.status == Migration.Status.RUNNING
    FeedItemRun.objects.filter(pk=second).update(status=Status.PUBLISHING)
    assert not ticker.finish_if_done(m)
    FeedItemRun.objects.filter(pk=second).update(status=Status.SEALED)
    assert ticker.tick() is None
    m.refresh_from_db()
    assert m.status == Migration.Status.DONE
    assert m.finished_at is not None


def test_two_ticks_at_once_start_one_run(m):
    approve(m, "post-1", "post-2")
    cache.add(ticker.LOCK_KEY, 1, 60)
    assert ticker.tick() is None
    assert not FeedItemRun.objects.filter(migration=m).exists()
    cache.delete(ticker.LOCK_KEY)
    assert ticker.tick() is not None
    assert FeedItemRun.objects.filter(migration=m).count() == 1


def feed_poll(m, *items):
    m.pipeline.enabled = True
    m.pipeline.save()
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=list(items),
        ),
    ):
        return poll_pipeline(m.pipeline)


def test_the_feed_skips_a_post_a_republish_has_a_run_for(m):
    approve(m, "post-1")
    run_id = ticker.tick()
    FeedItemRun.objects.filter(pk=run_id).update(status=Status.HELD)
    created = feed_poll(
        m,
        {
            "guid": "ghost-123",
            "link": "https://www.ghost.test/post-1/?utm_source=x",
            "title": "P1",
        },
        {"guid": "ghost-9", "link": "https://ghost.test/fresh/", "title": "Fresh"},
    )
    assert created == 1
    assert not FeedItemRun.objects.filter(item_key="ghost-123").exists()
    assert FeedItemRun.objects.filter(item_key="ghost-9").exists()


def test_the_feed_skips_by_guid_when_it_is_a_url(m):
    approve(m, "post-1")
    ticker.tick()
    assert feed_poll(m, {"guid": "https://ghost.test/post-1/", "title": "P1"}) == 0


def test_the_feed_still_publishes_a_post_whose_republish_run_was_skipped(m):
    approve(m, "post-1")
    run_id = ticker.tick()
    FeedItemRun.objects.filter(pk=run_id).update(status=Status.SKIPPED)
    created = feed_poll(
        m,
        {"guid": "ghost-123", "link": "https://ghost.test/post-1/", "title": "P1"},
    )
    assert created == 1


def test_the_feed_publishes_a_failed_post_of_a_cancelled_republish(m):
    approve(m, "post-1")
    run_id = ticker.tick()
    FeedItemRun.objects.filter(pk=run_id).update(status=Status.FAILED)
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.CANCELLED)
    created = feed_poll(
        m,
        {"guid": "ghost-123", "link": "https://ghost.test/post-1/", "title": "P1"},
    )
    assert created == 1


def test_another_publications_republish_does_not_stop_the_feed(
    m,
    other_ready_migration,
):
    approve(other_ready_migration, "post-1")
    MigrationCandidate.objects.filter(
        pk=cand(other_ready_migration, "post-1").pk,
    ).update(
        run=FeedItemRun.objects.create(
            pipeline=other_ready_migration.pipeline,
            migration=other_ready_migration,
            item_key="https://other.test/post-1",
            status=Status.HELD,
        ),
    )
    assert feed_poll(m, {"guid": "g", "link": "https://other.test/post-1/"}) == 1


def finish_and_change_publication(m):
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.DONE)
    m.pipeline.publication_seed_uid = OTHER_MIGRATION_PUBLICATION
    m.pipeline.save()


@pytest.mark.parametrize("state", [Status.SEALED, Status.HELD])
def test_the_feed_skips_its_republishs_posts_after_changing_publication(m, state):
    """A published post stays where it is: the feed doesn't publish it again."""
    approve(m, "post-1")
    run_id = ticker.tick()
    assert run_id is not None
    FeedItemRun.objects.filter(pk=run_id).update(status=state)
    finish_and_change_publication(m)
    item = {"guid": "ghost-123", "link": "https://ghost.test/post-1/", "title": "P1"}
    assert feed_poll(m, item) == 0


@pytest.mark.parametrize("state", [Status.SEALED, Status.HELD, Status.SKIPPED])
def test_a_republish_to_the_new_publication_starts_its_own_run(m, state):
    """The feed's run of the same post for the old publication is left alone."""
    approve(m, "post-1")
    first = ticker.tick()
    assert first is not None
    FeedItemRun.objects.filter(pk=first).update(status=state, seed_uid="0xold")
    finish_and_change_publication(m)
    b = second_republish(m, "post-1")
    Migration.objects.filter(pk=b.pk).update(
        publication_seed_uid=OTHER_MIGRATION_PUBLICATION,
    )
    b.refresh_from_db()
    approve(b, "post-1")
    second = ticker.tick()
    assert second is not None
    assert second != first
    assert started(second).migration_id == b.pk
    old = FeedItemRun.objects.get(pk=first)
    assert (old.migration_id, old.status, old.seed_uid) == (m.pk, state, "0xold")
    # A third for the same publication finds the second's run.
    FeedItemRun.objects.filter(pk=second).update(status=Status.SEALED)
    c = second_republish(b, "post-1")
    approve(c, "post-1")
    assert ticker.tick() is None
    assert cand(c, "post-1").duplicate_of_run_id == second


def timed_out_then_changed(m, status) -> FeedItemRun:
    """A feed run whose publish to the first publication went out with no answer,
    then the feed's publication changed."""
    run = feed_run(
        m,
        status=status,
        link="https://ghost.test/post-1/",
        item_key="https://ghost.test/post-1",
        property_bag={"publication": m.publication_seed_uid},
        nonce_from_block=900,
        nonce_sender="0x00000000000000000000000000000000000000bb",
    )
    finish_and_change_publication(m)
    return run


def test_a_feed_run_that_may_have_landed_holds_its_post_on_the_old_publication(m):
    run = timed_out_then_changed(m, Status.FAILED)
    b = second_republish(m, "post-1")
    b.pipeline = FeedPipeline.objects.create(
        wallet_address=m.wallet_address,
        publication_seed_uid=m.publication_seed_uid,
        feed_url="https://ghost.test/other.xml",
    )
    b.save()
    approve(b, "post-1")
    assert ticker.tick() is None
    assert cand(b, "post-1").duplicate_of_run_id == run.pk


@pytest.mark.parametrize("state", [Status.FAILED, Status.SKIPPED])
def test_a_republish_to_the_new_publication_leaves_a_run_that_may_have_landed(m, state):
    run = timed_out_then_changed(m, state)
    b = second_republish(m, "post-1")
    Migration.objects.filter(pk=b.pk).update(
        publication_seed_uid=OTHER_MIGRATION_PUBLICATION,
    )
    b.refresh_from_db()
    approve(b, "post-1")
    second = ticker.tick()
    assert second is not None
    assert second != run.pk
    run.refresh_from_db()
    assert (run.status, run.migration_id) == (state, None)


def test_setup_command_is_idempotent_and_in_deploy_setup():
    assert "setup_migration_queue_schedule" in SETUP_COMMANDS
    call_command("setup_migration_queue_schedule")
    call_command("setup_migration_queue_schedule")
    task = PeriodicTask.objects.get(name=ticker.MIGRATION_QUEUE_TASK_NAME)
    assert task.task == "permapress_api.auto_publish.tasks.feed_migration_queue"
    assert task.interval.every == ticker.TICK_SECONDS
    assert task.interval.period == "seconds"
    assert task.enabled
    assert (
        PeriodicTask.objects.filter(name=ticker.MIGRATION_QUEUE_TASK_NAME).count() == 1
    )


def test_the_task_runs_a_tick():
    from permapress_api.auto_publish.tasks import feed_migration_queue  # noqa: PLC0415

    with mock.patch.object(ticker, "tick", return_value=None) as tick:
        feed_migration_queue()
    tick.assert_called_once_with()


# --- A run a dead worker left: the sweep settles it (test_run_sweep.py) -----------


@pytest.mark.parametrize(
    "status",
    [Status.DETECTED, Status.MAPPED, Status.AWAITING_SIGNER, Status.PUBLISHING],
)
@pytest.mark.parametrize("age", [timedelta(0), timedelta(hours=2)])
def test_a_run_on_its_way_holds_the_republish_open(m, status, age):
    c = cand(m, "post-1")
    at = timezone.now() - age
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=c.canonical_url,
        status=status,
        created_at=at,
        queued_at=at,
    )
    MigrationCandidate.objects.filter(pk=c.pk).update(state=State.QUEUED, run=run)
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.RUNNING)
    ticker.tick()
    run.refresh_from_db()
    assert run.status == status
    m.refresh_from_db()
    assert m.status == Migration.Status.RUNNING
