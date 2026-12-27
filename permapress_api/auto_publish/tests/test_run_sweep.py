"""The sweep: a run whose worker died settles or offers Try again, unpublished."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.core.management import call_command
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish import run_sweep
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.run_claims import claim_settle
from permapress_api.auto_publish.services import RetryRefusedError
from permapress_api.auto_publish.services import cancel_run
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.site_migration import ticker
from permapress_api.auto_publish.tasks import publish_feed_item
from permapress_api.auto_publish.tasks import settle_publishing_run
from permapress_api.auto_publish.tests.conftest import MANAGED
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.models import Subscription
from permapress_api.users.management.commands.deploy_setup import SETUP_COMMANDS

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
SERVICES = "permapress_api.auto_publish.services"
TASKS = "permapress_api.auto_publish.tasks"
SEED_UID = "0x" + "11" * 32
TX = "0x" + "aa" * 32
USED_BLOCK = 900
POST = "https://ghost.test/post-1"
ITEM = {
    "title": "T",
    "content:encoded": "<p>T</p>",
    "link": "https://ghost.test/t/",
}
NOTHING_SENT = (
    "PermaPress stopped before publishing this post. Nothing went out, so Try again "
    "starts clean."
)
MAY_HAVE_GONE = (
    "PermaPress stopped while publishing this post, and it hasn't appeared on the "
    "chain. Try again checks again before publishing, so it can't go out twice."
)
WAITED_A_DAY = (
    "This post waited more than a day to publish, so PermaPress took it out of the "
    "queue."
)
PARTLY_SENT = (
    "Only part of this post went out before PermaPress stopped. Try again sends the "
    "rest."
)


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture(autouse=True)
def remap():
    with mock.patch(f"{TASKS}.map_feed_item.apply_async") as send:
        yield send


@pytest.fixture(autouse=True)
def remap_now():
    with mock.patch(f"{TASKS}.map_feed_item.delay") as send:
        yield send


@pytest.fixture(autouse=True)
def queue():
    with mock.patch(f"{TASKS}.publish_feed_item.delay") as send:
        yield send


@pytest.fixture
def m(ready_migration) -> Migration:
    """A Re-publish that is running, on a feed that is on, with Premium and a key."""
    Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_sweep",
        status="active",
    )
    make_grant(MIGRATION_WALLET)
    FeedPipeline.objects.filter(pk=ready_migration.pipeline_id).update(enabled=True)
    Migration.objects.filter(pk=ready_migration.pk).update(
        status=Migration.Status.RUNNING,
    )
    ready_migration.refresh_from_db()
    return ready_migration


@pytest.fixture
def feed(m) -> FeedPipeline:
    return FeedPipeline.objects.get(pk=m.pipeline_id)


def ago(**kw):
    return timezone.now() - timedelta(**kw)


def stranded(pipeline, status, age=None, **fields) -> FeedItemRun:
    """A run that last moved ``age`` ago (ten minutes: past the seven-minute window)."""
    at = timezone.now() - (age or timedelta(minutes=10))
    publishing = at if status == Status.PUBLISHING else None
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=fields.pop("item_key", "ep1"),
        item_title="T",
        raw_item=fields.pop("raw_item", {"title": "T"}),
        status=status,
        created_at=at,
        queued_at=fields.pop("queued_at", at),
        publishing_at=fields.pop("publishing_at", publishing),
        **fields,
    )


def sent(**fields) -> dict:
    """What a run keeps once a publish went out under its key."""
    return {
        "nonce_from_block": USED_BLOCK,
        "nonce_sender": MANAGED,
        "property_bag": {"title": "T", "publication": "pub-sent-to"},
        **fields,
    }


def candidate(m, slug="post-1") -> MigrationCandidate:
    return m.candidates.get(canonical_url=f"https://ghost.test/{slug}")


def approve(m, slug="post-1") -> None:
    c = candidate(m, slug)
    c.approval = MigrationApproval.objects.create(
        migration=m,
        list_hash=str(m.pk).ljust(64, "0"),
        candidate_ids=[c.pk],
        message="signed",
        signer=m.wallet_address,
        issued_at=timezone.now(),
    )
    c.state = State.APPROVED
    c.save()
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.RUNNING)
    m.refresh_from_db()


def republish_run(m, status, **fields) -> FeedItemRun:
    run = stranded(m.pipeline, status, migration=m, item_key=POST, **fields)
    MigrationCandidate.objects.filter(pk=candidate(m).pk).update(
        state=State.QUEUED,
        run=run,
    )
    return run


def set_republish(m, state) -> None:
    Migration.objects.filter(pk=m.pk).update(status=state)
    m.refresh_from_db()


def next_republish(m, pipeline=None) -> Migration:
    """Another Re-publish of the same site, with post-1 approved."""
    b = Migration.objects.create(
        wallet_address=m.wallet_address,
        publication_seed_uid=m.publication_seed_uid,
        pipeline=pipeline or m.pipeline,
        source_url=m.source_url,
        scope=m.scope,
        status=Migration.Status.READY,
    )
    c = candidate(m)
    MigrationCandidate.objects.create(
        migration=b,
        url=c.url,
        canonical_url=c.canonical_url,
        discovered_by=c.discovered_by,
        title=c.title,
        author_names=c.author_names,
        access=c.access,
        state=State.INSPECTED,
    )
    approve(b)
    return b


def other_feed(m) -> FeedPipeline:
    return FeedPipeline.objects.create(
        wallet_address=m.wallet_address,
        publication_seed_uid=m.publication_seed_uid,
        feed_url="https://ghost.test/other.xml",
        enabled=True,
    )


def sweep() -> dict[str, int]:
    return run_sweep.sweep(timezone.now())


# —— detected: no worker started it ——


def test_a_lost_detected_run_is_queued_again(feed, remap):
    run = stranded(feed, Status.DETECTED)
    before = run.queued_at
    assert sweep()["queued_again"] == 1
    # Short-lived, so a long queue doesn't collect a copy per sweep.
    remap.assert_called_once_with(args=[run.pk], expires=60)
    run.refresh_from_db()
    assert (run.status, run.error, run.queued_at) == (Status.DETECTED, "", before)


def test_a_detected_run_never_stamped_is_swept_by_when_it_was_created(feed, remap):
    stranded(feed, Status.DETECTED, queued_at=None)
    assert sweep()["queued_again"] == 1


@pytest.mark.parametrize("why", ["feed_off", "too_old"])
def test_a_detected_run_that_may_not_go_on_fails(feed, remap, why):
    old = timedelta(hours=25) if why == "too_old" else None
    run = stranded(feed, Status.DETECTED, old)
    if why == "feed_off":
        FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    assert sweep()["failed"] == 1
    remap.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, NOTHING_SENT)


@pytest.mark.parametrize(
    ("state", "goes_on"),
    [
        (Migration.Status.RUNNING, True),
        (Migration.Status.DONE, True),
        (Migration.Status.PAUSED, False),
        (Migration.Status.CANCELLED, False),
        (Migration.Status.FAILED, False),
    ],
)
def test_a_republish_run_goes_by_its_republish_not_the_feed(m, remap, state, goes_on):
    FeedPipeline.objects.filter(pk=m.pipeline_id).update(enabled=False)
    run = republish_run(m, Status.DETECTED)
    set_republish(m, state)
    sweep()
    run.refresh_from_db()
    assert run.status == (Status.DETECTED if goes_on else Status.FAILED)
    assert remap.called is goes_on


# —— mapped: a worker started it ——


def test_a_stranded_map_fails_and_try_again_takes_it(feed, remap, remap_now):
    run = stranded(feed, Status.MAPPED)
    assert sweep()["failed"] == 1
    remap.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, NOTHING_SENT)
    retry_run(run)
    remap_now.assert_called_once_with(run.pk)


@pytest.mark.parametrize("state", [Status.DETECTED, Status.MAPPED])
def test_a_run_sent_before_says_so_and_keeps_where_it_went(feed, state):
    FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    run = stranded(feed, state, **sent())
    sweep()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, MAY_HAVE_GONE)
    assert run.nonce_from_block == USED_BLOCK
    assert run.nonce_sender == MANAGED
    assert run.publish_try == 1
    assert run.property_bag == {"title": "T", "publication": "pub-sent-to"}


@pytest.mark.parametrize("state", [Status.DETECTED, Status.MAPPED])
def test_a_run_inside_the_window_is_left_alone(feed, remap, state):
    run = stranded(feed, state, timedelta(minutes=6))
    sweep()
    run.refresh_from_db()
    assert run.status == state
    remap.assert_not_called()


@pytest.mark.parametrize("state", [Status.DETECTED, Status.MAPPED])
def test_a_run_on_another_chain_is_left_alone(feed, remap, state):
    run = stranded(feed, state)
    FeedPipeline.objects.filter(pk=feed.pk).update(chain_id=1)
    sweep()
    run.refresh_from_db()
    assert run.status == state
    remap.assert_not_called()


@pytest.mark.parametrize(
    "state",
    [Status.FAILED, Status.HELD, Status.SKIPPED, Status.SEALED, Status.TESTED],
)
def test_a_settled_run_is_left_alone(feed, state):
    run = stranded(feed, state, error="as it was")
    assert not any(sweep().values())
    run.refresh_from_db()
    assert (run.status, run.error) == (state, "as it was")


def test_a_run_claimed_between_the_read_and_the_write_is_left_alone(feed):
    FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    run = stranded(feed, Status.DETECTED)
    real = run_sweep.why_not

    def claimed_meanwhile(read, now):
        FeedItemRun.objects.filter(pk=run.pk).update(
            status=Status.MAPPED,
            queued_at=timezone.now(),
        )
        return real(read, now)

    with mock.patch.object(run_sweep, "why_not", side_effect=claimed_meanwhile):
        assert sweep()["failed"] == 0
    run.refresh_from_db()
    assert run.status == Status.MAPPED


def test_a_run_tried_again_between_the_read_and_the_write_is_left_alone(feed):
    """The same status as was read, but a new try: its time has moved."""
    FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    run = stranded(feed, Status.DETECTED)
    real = run_sweep.why_not

    def tried_again_meanwhile(read, now):
        FeedItemRun.objects.filter(pk=run.pk).update(queued_at=timezone.now())
        return real(read, now)

    with mock.patch.object(run_sweep, "why_not", side_effect=tried_again_meanwhile):
        assert sweep()["failed"] == 0


def test_a_late_message_after_the_sweep_queues_nothing(feed, queue):
    run = stranded(feed, Status.MAPPED)
    sweep()
    map_run(run.pk)
    queue.assert_not_called()
    run.refresh_from_db()
    assert run.status == Status.FAILED


def test_a_sweep_takes_the_oldest_fifty_of_each_state(feed):
    for i in range(52):
        stranded(
            feed,
            Status.MAPPED,
            timedelta(minutes=60 - i) if i < 50 else timedelta(minutes=9),  # noqa: PLR2004
            item_key=f"ep{i}",
        )
    assert sweep()["failed"] == run_sweep.SWEEP_BATCH
    left = FeedItemRun.objects.filter(status=Status.MAPPED)
    assert set(left.values_list("item_key", flat=True)) == {"ep50", "ep51"}


# —— publishing: a send may have landed ——


@pytest.fixture
def settle(m):
    """Sweep, and run each settle task it queues, with the chain giving one answer."""

    def go(landed) -> mock.MagicMock:
        answer = (
            {"side_effect": landed}
            if isinstance(landed, Exception) or callable(landed)
            else {"return_value": landed}
        )
        with (
            mock.patch(f"{TASKS}.settle_publishing_run.apply_async") as send,
            mock.patch(f"{SERVICES}.lookup_nonce_key", **answer) as look,
            mock.patch(f"{SERVICES}.publish_property_bag") as publish,
        ):
            sweep()
            for call in send.call_args_list:
                assert call.kwargs["expires"] == 60  # noqa: PLR2004
                settle_publishing_run(*call.kwargs["args"])
        publish.assert_not_called()
        return look

    return go


def test_a_seal_the_worker_never_recorded_is_published(feed, settle):
    run = stranded(feed, Status.PUBLISHING, **sent())
    with mock.patch(f"{SERVICES}.mark_pending") as anchor:
        look = settle({"outcome": "sealed", "seedUid": SEED_UID})
    look.assert_called_once_with(
        managed_address=MANAGED,
        nonce_key=f"run:{run.pk}:1",
        from_block=USED_BLOCK,
    )
    anchor.assert_called_once()
    run.refresh_from_db()
    assert (run.status, run.seed_uid, run.error) == (Status.SEALED, SEED_UID, "")


@pytest.mark.parametrize(
    ("landed", "error"),
    [
        ({"outcome": "none"}, MAY_HAVE_GONE),
        (
            {"outcome": "partial", "transactionHash": TX},
            PARTLY_SENT,
        ),
        (
            RuntimeError("RPC down"),
            "Couldn't check whether an earlier try was published: RPC down",
        ),
    ],
)
def test_a_publish_not_shown_to_have_ended_keeps_its_key(feed, settle, landed, error):
    run = stranded(feed, Status.PUBLISHING, **sent())
    settle(landed)
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, error)
    assert (run.publish_try, run.nonce_from_block) == (1, USED_BLOCK)
    assert run.nonce_sender == MANAGED
    assert run.property_bag == sent()["property_bag"]
    assert run.needs_check is False
    assert run.seed_uid == ""


def test_a_revert_moves_the_run_to_its_next_key(feed, settle):
    run = stranded(feed, Status.PUBLISHING, **sent())
    settle({"outcome": "reverted", "transactionHash": TX})
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.error == (
        "The chain refused this post, so nothing was published. Try again sends it "
        "again."
    )
    assert (run.publish_try, run.nonce_from_block) == (2, None)


def test_a_landing_that_cant_be_matched_goes_to_support(feed, settle):
    run = stranded(feed, Status.PUBLISHING, **sent())
    settle({"outcome": "needs_check", "seedUids": [], "transactionHash": TX})
    run.refresh_from_db()
    assert (run.status, run.needs_check) == (Status.FAILED, True)
    assert TX in run.error
    with pytest.raises(RetryRefusedError, match="Support needs to check"):
        retry_run(run)


def test_a_publish_with_no_block_saved_sent_nothing(feed, settle):
    run = stranded(feed, Status.PUBLISHING)
    settle(AssertionError("nothing to ask")).assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, NOTHING_SENT)


def test_two_settle_tasks_for_one_run_ask_once(feed):
    run = stranded(feed, Status.PUBLISHING, **sent())

    def another(**_k):
        settle_publishing_run(run.pk)
        return {"outcome": "none"}

    with mock.patch(f"{SERVICES}.lookup_nonce_key", side_effect=another) as look:
        settle_publishing_run(run.pk)
        settle_publishing_run(run.pk)
    look.assert_called_once()


def test_a_settle_that_dies_is_taken_up_after_another_window(feed, settle):
    run = stranded(feed, Status.PUBLISHING, **sent())
    assert claim_settle(run.pk, timezone.now()) is not None
    settle({"outcome": "none"}).assert_not_called()
    FeedItemRun.objects.filter(pk=run.pk).update(publishing_at=ago(minutes=8))
    settle({"outcome": "none"}).assert_called_once()


def test_a_publish_inside_the_window_is_not_asked_about(feed, settle):
    run = stranded(feed, Status.PUBLISHING, publishing_at=ago(minutes=6), **sent())
    settle({"outcome": "none"}).assert_not_called()
    assert claim_settle(run.pk, timezone.now()) is None
    run.refresh_from_db()
    assert run.status == Status.PUBLISHING


def test_the_worker_a_sweep_overtook_sends_nothing(feed):
    """Its claim is gone once the sweep takes the run to ask about it."""
    run = stranded(feed, Status.AWAITING_SIGNER, **sent())

    def swept(_grant):
        FeedItemRun.objects.filter(pk=run.pk).update(publishing_at=ago(minutes=8))
        settle_publishing_run(run.pk)
        return {}

    with (
        mock.patch(f"{SERVICES}.session_key_for_publish", side_effect=swept),
        mock.patch(f"{SERVICES}.lookup_nonce_key", return_value={"outcome": "none"}),
        mock.patch(f"{SERVICES}.publish_property_bag") as publish,
    ):
        publish_run(run.pk)
    publish.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, MAY_HAVE_GONE)


def test_a_first_send_that_lands_during_try_again_is_one_post(feed, settle, sidecar):
    run = stranded(feed, Status.PUBLISHING, raw_item=ITEM, **sent())
    settle({"outcome": "none"})
    run = FeedItemRun.objects.get(pk=run.pk)
    retry_run(run)
    with mock.patch(f"{SERVICES}.lookup_nonce_key", return_value={"outcome": "none"}):
        map_run(run.pk)
    # feed-publish finds the key spent by the first send, and says what it sealed.
    spent = {"outcome": "sealed", "seedUid": SEED_UID, "transactionHash": TX}
    with (
        mock.patch(f"{SERVICES}.session_key_for_publish", return_value={}),
        mock.patch(f"{SERVICES}.publish_property_bag", return_value=spent) as publish,
    ):
        publish_run(run.pk)
    publish.assert_called_once()
    assert publish.call_args.kwargs["nonce_key"] == f"run:{run.pk}:1"
    assert publish.call_args.kwargs["from_block"] == USED_BLOCK
    run = FeedItemRun.objects.get(pk=run.pk)
    assert (run.status, run.seed_uid) == (Status.SEALED, SEED_UID)


def test_try_again_keeps_the_publication_it_was_sent_to(feed, settle, sidecar):
    run = stranded(feed, Status.PUBLISHING, raw_item=ITEM, **sent())
    FeedPipeline.objects.filter(pk=feed.pk).update(publication_seed_uid="pub-new")
    settle({"outcome": "none"})
    run = FeedItemRun.objects.get(pk=run.pk)
    retry_run(run)
    with mock.patch(f"{SERVICES}.lookup_nonce_key", return_value={"outcome": "none"}):
        map_run(run.pk)
    run = FeedItemRun.objects.get(pk=run.pk)
    assert run.status == Status.AWAITING_SIGNER, run.error
    assert run.property_bag is not None
    assert run.property_bag["publication"] == "pub-sent-to"


@pytest.mark.parametrize("outcome", ["sealed", "none", "reverted", "needs_check"])
def test_a_feed_deleted_during_the_lookup_raises_nothing(feed, settle, outcome):
    run = stranded(feed, Status.PUBLISHING, **sent())

    def deleted(**_k):
        Migration.objects.filter(pipeline=feed).update(pipeline=None)
        FeedPipeline.objects.filter(pk=feed.pk).delete()
        return {"outcome": outcome, "seedUid": SEED_UID}

    settle(deleted)
    assert not FeedItemRun.objects.filter(pk=run.pk).exists()


@pytest.mark.parametrize("ended", ["feed_off", "premium"])
def test_a_seal_is_recorded_with_the_feed_off_or_premium_ended(feed, settle, ended):
    run = stranded(feed, Status.PUBLISHING, timedelta(days=3), **sent())
    if ended == "premium":
        Subscription.objects.update(status="canceled")
    FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    settle({"outcome": "sealed", "seedUid": SEED_UID})
    run.refresh_from_db()
    assert run.status == Status.SEALED


@pytest.mark.parametrize("landed", [{"outcome": "none"}, RuntimeError("RPC down")])
def test_a_cancel_after_the_lookup_keeps_the_post_held(m, settle, landed):
    run = republish_run(m, Status.PUBLISHING, **sent())
    settle(landed)
    set_republish(m, Migration.Status.CANCELLED)
    b = next_republish(m, other_feed(m))
    assert ticker.tick() is None
    assert candidate(b).duplicate_of_run_id == run.pk


def test_a_republishs_late_seal_is_stamped_and_finishes_it(m, settle):
    republish_run(m, Status.PUBLISHING, **sent())
    settle({"outcome": "sealed", "seedUid": SEED_UID})
    assert candidate(m).sealed_at is not None
    with mock.patch.object(ticker, "schedule_republish_email"):
        ticker.tick()
    m.refresh_from_db()
    assert m.status == Migration.Status.DONE


def test_a_sweep_asks_about_twenty_at_most(feed):
    for i in range(22):
        stranded(feed, Status.PUBLISHING, item_key=f"ep{i}", **sent())
    with mock.patch(f"{TASKS}.settle_publishing_run.apply_async") as send:
        assert sweep()["asked"] == 20  # noqa: PLR2004
    assert send.call_count == 20  # noqa: PLR2004


def test_a_settle_runs_off_the_publish_queue(settings):
    assert settle_publishing_run.name not in settings.CELERY_TASK_ROUTES
    assert settle_publishing_run.soft_time_limit == 45  # noqa: PLR2004
    assert settle_publishing_run.time_limit == 60  # noqa: PLR2004


# —— awaiting_signer: a message is a turn, and the oldest post takes it ——


@pytest.fixture
def requeue():
    with mock.patch(f"{TASKS}.publish_feed_item.apply_async") as send:
        yield send


@pytest.fixture
def published(m):
    """The runs published, in order; feed-publish seals each one."""
    order: list[int] = []

    def seal(**kwargs):
        order.append(int(kwargs["nonce_key"].split(":")[1]))
        return {"outcome": "sealed", "seedUid": SEED_UID}

    with (
        mock.patch(f"{SERVICES}.session_key_for_publish", return_value={}),
        mock.patch(f"{SERVICES}.publish_property_bag", side_effect=seal),
    ):
        yield order


def waiting(pipeline, key, age, **fields) -> FeedItemRun:
    fields.setdefault("property_bag", {"title": "T"})
    return stranded(pipeline, Status.AWAITING_SIGNER, age, item_key=key, **fields)


def three_waiting(feed) -> list[FeedItemRun]:
    # Made out of order: the place in line is queued_at, not the id.
    b = waiting(feed, "b", timedelta(minutes=9))
    a = waiting(feed, "a", timedelta(minutes=10))
    c = waiting(feed, "c", timedelta(minutes=1))
    return [a, b, c]


def test_the_next_message_publishes_the_post_whose_message_was_lost(feed, published):
    a, _b, c = three_waiting(feed)
    publish_feed_item(c.pk)
    assert published == [a.pk]


def test_after_a_sweep_every_post_goes_out_once_in_order(feed, published, requeue):
    runs = three_waiting(feed)
    publish_feed_item(runs[2].pk)
    assert sweep()["queued_again"] == 1
    requeue.assert_called_once_with(args=[runs[1].pk], expires=60)
    publish_feed_item(runs[1].pk)
    # A late or repeated message is a turn too.
    publish_feed_item(runs[0].pk)
    publish_feed_item(runs[0].pk)
    assert published == [r.pk for r in runs]


def test_posts_queued_at_once_go_by_id(feed, published):
    first = waiting(feed, "a", timedelta(minutes=1))
    second = waiting(feed, "b", timedelta(minutes=1), queued_at=first.queued_at)
    publish_feed_item(second.pk)
    assert published == [first.pk]


def test_a_swept_post_keeps_its_place(feed, requeue):
    run = waiting(feed, "a", timedelta(minutes=10))
    before = run.queued_at
    sweep()
    run.refresh_from_db()
    assert (run.status, run.queued_at) == (Status.AWAITING_SIGNER, before)


@pytest.fixture
def cancelled_republish(other_ready_migration) -> Migration:
    set_republish(other_ready_migration, Migration.Status.CANCELLED)
    return other_ready_migration


@pytest.mark.parametrize("why", ["feed_off", "cancelled"])
def test_a_turn_passes_over_a_post_that_may_not_go(
    feed,
    published,
    cancelled_republish,
    why,
):
    other = cancelled_republish.pipeline
    first = waiting(
        other,
        "a",
        timedelta(minutes=10),
        migration=cancelled_republish if why == "cancelled" else None,
    )
    second = waiting(feed, "b", timedelta(minutes=1))
    publish_feed_item(second.pk)
    assert published == [second.pk]
    first.refresh_from_db()
    assert (first.status, first.queued_at) == (Status.HELD, None)


def test_a_post_that_just_queued_goes_out_though_its_feed_went_off(feed, published):
    """Turning a feed off never stopped a post on its way (0158)."""
    run = waiting(feed, "a", timedelta(minutes=1))
    FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    publish_feed_item(run.pk)
    assert published == [run.pk]


def test_while_something_publishes_the_sweep_queues_nothing(feed, requeue):
    waits = waiting(feed, "a", timedelta(minutes=10))
    stranded(feed, Status.PUBLISHING, timedelta(minutes=2), item_key="busy")
    off = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid="pub-off",
        feed_url="https://ghost.test/off.xml",
    )
    taken = waiting(off, "a", timedelta(minutes=10))
    counts = sweep()
    assert (counts["queued_again"], counts["held"]) == (0, 1)
    requeue.assert_not_called()
    waits.refresh_from_db()
    taken.refresh_from_db()
    assert (waits.status, taken.status) == (Status.AWAITING_SIGNER, Status.HELD)


def test_another_chains_publish_does_not_stop_the_sweep(feed, requeue):
    waiting(feed, "a", timedelta(minutes=10))
    elsewhere = other_feed_on_chain(1)
    stranded(elsewhere, Status.PUBLISHING, timedelta(minutes=2))
    assert sweep()["queued_again"] == 1


def other_feed_on_chain(chain_id) -> FeedPipeline:
    return FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid="pub-elsewhere",
        feed_url="https://ghost.test/chain.xml",
        chain_id=chain_id,
        enabled=True,
    )


def test_a_message_with_nothing_queued_does_nothing(feed, published):
    run = stranded(feed, Status.HELD)
    publish_feed_item(run.pk)
    assert published == []


def test_a_cancel_between_the_pick_and_the_claim_gives_the_turn_on(feed, published):
    first = waiting(feed, "a", timedelta(minutes=2))
    second = waiting(feed, "b", timedelta(minutes=1))
    real = run_sweep.next_queued

    def cancelled(now):
        run = real(now)
        if run is not None and run.pk == first.pk:
            cancel_run(FeedItemRun.objects.get(pk=run.pk))
        return run

    with mock.patch(f"{TASKS}.next_queued", side_effect=cancelled):
        publish_feed_item(first.pk)
    assert published == [second.pk]
    first.refresh_from_db()
    assert first.status == Status.HELD


@pytest.mark.parametrize(
    ("why", "sentence"),
    [
        (
            "too_old",
            WAITED_A_DAY,
        ),
        ("feed_off", "Auto-publish was turned off before this post went out."),
        ("paused", "The Re-publish was paused before this post went out."),
        ("cancelled", "The Re-publish was cancelled before this post went out."),
    ],
)
def test_a_queued_post_that_may_not_go_on_is_held(m, feed, requeue, why, sentence):
    age = timedelta(hours=25) if why == "too_old" else timedelta(minutes=10)
    of = m if why in ("paused", "cancelled") else None
    run = waiting(feed, "a", age, migration=of, **sent())
    if why == "feed_off":
        FeedPipeline.objects.filter(pk=feed.pk).update(enabled=False)
    elif of is not None:
        set_republish(m, why)
    assert sweep()["held"] == 1
    requeue.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error, run.queued_at) == (Status.HELD, sentence, None)
    # Where an earlier try went stays: Try again asks the chain about it.
    assert run.nonce_from_block == USED_BLOCK
    assert run.property_bag == sent()["property_bag"]


def test_a_post_over_a_day_old_is_never_picked(feed, published):
    old = waiting(feed, "a", timedelta(hours=25))
    publish_feed_item(old.pk)
    assert published == []
    old.refresh_from_db()
    assert old.status == Status.AWAITING_SIGNER


def test_a_post_cancelled_during_the_sweep_stays_cancelled(feed):
    run = waiting(feed, "a", timedelta(hours=25))
    real = run_sweep.why_not

    def cancelled(read, now):
        cancel_run(FeedItemRun.objects.get(pk=run.pk))
        return real(read, now)

    with mock.patch.object(run_sweep, "why_not", side_effect=cancelled):
        assert sweep()["held"] == 0
    run.refresh_from_db()
    assert run.error == "Taken out of the queue."


def test_a_turn_on_another_chains_post_seals_nothing(feed, published):
    run = waiting(other_feed_on_chain(1), "a", timedelta(minutes=1))
    publish_feed_item(run.pk)
    assert published == []
    run.refresh_from_db()
    assert run.status == Status.SKIPPED


# —— A Re-publish's stranded run ——


def test_a_republish_whose_last_run_was_stranded_finishes(m):
    republish_run(m, Status.MAPPED)
    ticker.tick()
    m.refresh_from_db()
    assert m.status == Migration.Status.RUNNING
    sweep()
    with mock.patch.object(ticker, "schedule_republish_email"):
        ticker.tick()
    m.refresh_from_db()
    assert m.status == Migration.Status.DONE


@pytest.mark.parametrize("cancelled", ["before", "after"])
@pytest.mark.parametrize("trace", [{"nonce_from_block": 900}, {"needs_check": True}])
def test_a_run_that_may_have_landed_holds_its_post_after_a_cancel(m, cancelled, trace):
    fields = sent(nonce_from_block=None, nonce_sender="") | trace
    run = republish_run(m, Status.MAPPED, **fields)
    if cancelled == "before":
        set_republish(m, Migration.Status.CANCELLED)
    sweep()
    set_republish(m, Migration.Status.CANCELLED)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    pipeline = other_feed(m)
    b = next_republish(m, pipeline)
    assert ticker.tick() is None
    c = candidate(b)
    assert (c.excluded_reason, c.duplicate_of_run_id) == (Reason.DUPLICATE, run.pk)
    # The feed of that publication leaves the post too.
    scopes = ticker.migrated_urls(pipeline)
    assert ticker.held_by_republish({"link": POST}, scopes)


@pytest.mark.parametrize("state", [Status.HELD, Status.FAILED, Status.SKIPPED])
def test_the_same_feeds_next_republish_takes_the_run_and_asks_the_chain(m, state):
    run = republish_run(m, state, **sent())
    set_republish(m, Migration.Status.CANCELLED)
    b = next_republish(m)
    assert ticker.tick() == run.pk
    run.refresh_from_db()
    assert (run.migration_id, run.status) == (b.pk, Status.DETECTED)
    assert (run.nonce_from_block, run.publish_try) == (USED_BLOCK, 1)
    landed = {"outcome": "sealed", "seedUid": SEED_UID}
    with mock.patch(f"{SERVICES}.lookup_nonce_key", return_value=landed) as look:
        map_run(run.pk)
    assert look.call_args.kwargs["nonce_key"] == f"run:{run.pk}:1"
    run.refresh_from_db()
    assert (run.status, run.seed_uid) == (Status.SEALED, SEED_UID)


def test_a_run_support_must_check_is_not_taken_over(m):
    run = republish_run(m, Status.FAILED, needs_check=True, **sent())
    set_republish(m, Migration.Status.CANCELLED)
    b = next_republish(m)
    assert ticker.tick() is None
    assert candidate(b).duplicate_of_run_id == run.pk


def test_a_takeover_still_sees_another_run_that_holds_the_post(m):
    """Its own old run doesn't hide the same post sealed through another feed."""
    run = republish_run(m, Status.FAILED, **sent())
    set_republish(m, Migration.Status.CANCELLED)
    sealed = stranded(
        other_feed(m),
        Status.SEALED,
        item_key="elsewhere",
        raw_item={"link": f"{POST}/"},
    )
    b = next_republish(m)
    assert ticker.tick() is None
    assert candidate(b).duplicate_of_run_id == sealed.pk
    run.refresh_from_db()
    assert run.status == Status.FAILED


def test_a_landed_revert_frees_the_post_for_another_feed(m):
    # publish_try 2 with no block: the first key's revert landed, nothing sent since.
    republish_run(m, Status.FAILED, publish_try=2)
    set_republish(m, Migration.Status.CANCELLED)
    b = next_republish(m, other_feed(m))
    run_id = ticker.tick()
    assert run_id is not None
    assert candidate(b).run_id == run_id


def test_a_sent_run_skipped_after_a_cancel_holds_its_post(m):
    """Try again, then Cancel before the map: skipped, yet the first send may land."""
    run = republish_run(m, Status.DETECTED, **sent())
    set_republish(m, Migration.Status.CANCELLED)
    with mock.patch(f"{SERVICES}.lookup_nonce_key", return_value={"outcome": "none"}):
        map_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.SKIPPED
    b = next_republish(m, other_feed(m))
    assert ticker.tick() is None
    assert candidate(b).duplicate_of_run_id == run.pk


# —— The schedule ——


def test_setup_is_idempotent_and_runs_on_every_deploy():
    assert "setup_run_sweep_schedule" in SETUP_COMMANDS
    call_command("setup_run_sweep_schedule")
    call_command("setup_run_sweep_schedule")
    task = PeriodicTask.objects.get(name=run_sweep.SWEEP_TASK_NAME)
    assert task.task == f"{TASKS}.sweep_stalled_runs"
    assert (task.interval.every, task.interval.period) == (1, "minutes")
    # A sweep left over from an outage has nothing the next one doesn't.
    assert task.expire_seconds == 60  # noqa: PLR2004
    assert task.enabled


def test_the_task_sweeps(feed):
    from permapress_api.auto_publish.tasks import sweep_stalled_runs  # noqa: PLC0415

    run = stranded(feed, Status.MAPPED)
    assert sweep_stalled_runs()["failed"] == 1
    run.refresh_from_db()
    assert run.status == Status.FAILED
