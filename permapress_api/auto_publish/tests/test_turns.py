"""Publish turns: who may send now, who goes next, and which runs count as large."""

from __future__ import annotations

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from datetime import timedelta
from http import HTTPStatus
from unittest import mock

import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.db import IntegrityError
from django.db import connection
from django.db import transaction
from django.utils import timezone

from permapress_api.auto_publish import constants
from permapress_api.auto_publish import run_sweep
from permapress_api.auto_publish import turns
from permapress_api.auto_publish.authors import UNASSIGNED_AS_STAND_IN
from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishTurn
from permapress_api.auto_publish.models import StandInMint
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.tasks import publish_feed_item
from permapress_api.billing.models import Subscription
from permapress_api.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
WALLET = "0x00000000000000000000000000000000000000e1"
MANAGED = "0x00000000000000000000000000000000000000bb"
SERVICES = "permapress_api.auto_publish.services"
LIMIT = 200
BAG = {"title": "T", "slug": "t", "html": ""}


def bag_of(size: int) -> dict:
    """A publishable bag that is ``size`` bytes as JSON."""
    padding = size - len(json.dumps(BAG))
    return {**BAG, "html": "x" * padding}


def take(account: str = WALLET) -> PublishTurn:
    return PublishTurn.objects.create(
        account=account,
        payer=account,
        kind="post",
        expires_at=timezone.now() + timedelta(minutes=7),
    )


@pytest.fixture(autouse=True)
def small_limit(monkeypatch):
    monkeypatch.setattr(constants, "LARGE_BAG_BYTES", LIMIT)


@pytest.fixture
def run() -> FeedItemRun:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_turns",
        status="active",
    )
    pipeline = FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid="pub-turns",
        feed_url="https://example.com/rss",
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [{"sourceId": "rss-title", "propertyName": "title"}],
        },
        enabled=True,
    )
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep1",
        raw_item={"title": "T"},
    )


def map_with(run: FeedItemRun, bag: dict) -> None:
    with (
        mock.patch(f"{SERVICES}.compose_property_bag", return_value=bag),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.AWAITING_SIGNER


def test_an_account_has_one_turn():
    take()
    with pytest.raises(IntegrityError), transaction.atomic():
        take()


def test_an_account_in_another_case_is_the_same_account():
    take(WALLET)
    with pytest.raises(IntegrityError), transaction.atomic():
        take("0x" + WALLET[2:].upper())


@pytest.mark.parametrize(("size", "large"), [(LIMIT, False), (LIMIT + 1, True)])
def test_a_bag_over_the_limit_is_large(run, size, large):
    map_with(run, bag_of(size))
    assert run.large is large


def test_a_retry_with_a_smaller_bag_is_not_large(run):
    map_with(run, bag_of(LIMIT + 1))
    assert run.large is True
    FeedItemRun.objects.filter(pk=run.pk).update(status=Status.DETECTED)
    map_with(run, bag_of(LIMIT))
    assert run.large is False


@pytest.mark.parametrize("superuser", [False, True])
def test_only_a_superuser_may_delete_a_turn_and_nobody_edits_one(client, superuser):
    turn = take()
    staff = UserFactory.create(is_staff=True, is_superuser=superuser)
    if not superuser:
        staff.user_permissions.set(
            Permission.objects.filter(content_type__model="publishturn"),
        )
    client.force_login(staff)
    url = f"/admin/auto_publish/publishturn/{turn.pk}/"

    assert client.get(f"{url}change/").status_code == HTTPStatus.OK
    client.post(f"{url}change/", {"account": "0xother"})
    assert PublishTurn.objects.get(pk=turn.pk).account == WALLET

    client.post(f"{url}delete/", {"post": "yes"})
    assert PublishTurn.objects.filter(pk=turn.pk).exists() is not superuser


# --- taking and releasing a turn ---------------------------------------------------

TASKS = "permapress_api.auto_publish.tasks"
TURN_SECONDS = 420


def address(owner: str) -> str:
    return "0x" + owner.lower().encode().hex().rjust(40, "0")


def pipeline_of(owner: str, **fields) -> FeedPipeline:
    pipeline, _created = FeedPipeline.objects.get_or_create(
        wallet_address=address(owner),
        defaults={
            "publication_seed_uid": f"pub-{owner}",
            "feed_url": "https://example.com/rss",
            "enabled": True,
            **fields,
        },
    )
    return pipeline


def add_run(owner: str, **fields) -> FeedItemRun:
    return FeedItemRun.objects.create(
        pipeline=pipeline_of(owner),
        item_key=f"item-{FeedItemRun.objects.count()}",
        property_bag=BAG,
        **fields,
    )


def queued(owner: str, minutes_ago: float, *, large: bool = False) -> FeedItemRun:
    at = timezone.now() - timedelta(minutes=minutes_ago)
    return add_run(
        owner,
        status=Status.AWAITING_SIGNER,
        created_at=at,
        queued_at=at,
        large=large,
    )


def due_copy(owner: str, minutes_ago: float, *, large: bool = False) -> FeedItemRun:
    return add_run(
        owner,
        status=Status.SEALED,
        anchor_status=FeedItemRun.AnchorStatus.PENDING,
        anchor_next_at=timezone.now() - timedelta(minutes=minutes_ago),
        large=large,
    )


def take_run(now: datetime | None = None) -> int | None:
    """Take a turn; the run it is for."""
    turn = turns.take(now or timezone.now())
    return turn.work.run_id if turn else None


@pytest.fixture
def preserved_copy(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def sent():
    with mock.patch(f"{TASKS}.publish_feed_item.apply_async") as send:
        yield send


def test_the_oldest_post_goes_first():
    queued("b", 1)
    oldest = queued("a", 2)
    now = timezone.now()

    turn = turns.take(now)

    assert turn is not None
    assert turn.work.run_id == oldest.pk
    oldest.refresh_from_db()
    assert oldest.status == Status.PUBLISHING
    row = PublishTurn.objects.get()
    assert (row.account, row.payer, row.kind) == (address("a"), address("a"), "post")
    assert row.run_id == oldest.pk
    assert row.token == turn.token
    assert row.expires_at == now + timedelta(seconds=TURN_SECONDS)


def test_nothing_queued_takes_nothing():
    assert turns.take(timezone.now()) is None
    assert not PublishTurn.objects.exists()


def test_a_post_is_sent_with_its_claim():
    run = queued("a", 1)
    turn = turns.take(timezone.now())
    assert turn is not None
    with mock.patch(f"{SERVICES}.publish_claimed") as publish:
        turn.work.send(turn.claimed)
    publish.assert_called_once_with(run.pk, turn.claimed)
    assert turn.claimed.held()


def test_an_account_waits_for_its_own_turn():
    queued("a", 5)
    waiting = queued("a", 4)
    other = queued("b", 1)
    take_run()

    assert take_run() == other.pk
    assert take_run() is None
    waiting.refresh_from_db()
    assert waiting.status == Status.AWAITING_SIGNER


def test_an_account_in_another_case_waits_too():
    mixed = "0x" + "Ab" * 20
    for index, wallet in enumerate([mixed, mixed.lower(), "0x" + "AB" * 20]):
        pipeline = FeedPipeline.objects.create(
            wallet_address=wallet,
            publication_seed_uid=f"pub-{index}",
            enabled=True,
        )
        FeedItemRun.objects.create(
            pipeline=pipeline,
            item_key="ep1",
            status=Status.AWAITING_SIGNER,
            queued_at=timezone.now(),
        )

    assert take_run() is not None
    assert take_run() is None


def test_three_at_once_and_no_more():
    runs = [queued(owner, 5 - i) for i, owner in enumerate("abcd")]
    assert turns.free_turns(timezone.now()) == 3  # noqa: PLR2004

    assert [take_run() for _ in range(4)] == [*(r.pk for r in runs[:3]), None]
    assert turns.free_turns(timezone.now()) == 0


def test_the_number_of_turns_is_a_setting(settings):
    settings.PUBLISH_TURNS = 1
    first = queued("a", 2)
    queued("b", 1)
    assert [take_run(), take_run()] == [first.pk, None]


def test_a_payer_has_two_of_the_three(monkeypatch):
    own = address("d")
    monkeypatch.setattr(
        turns,
        "payer_of",
        lambda pipeline: own if pipeline.wallet_address == own else "p",
    )
    a, b, _c, d = (queued(owner, 5 - i) for i, owner in enumerate("abcd"))

    assert [take_run() for _ in range(4)] == [a.pk, b.pk, d.pk, None]


def test_two_hundred_posts_do_not_hold_up_another_owner(django_assert_max_num_queries):
    pipeline = pipeline_of("a")
    start = timezone.now() - timedelta(hours=5)
    FeedItemRun.objects.bulk_create(
        FeedItemRun(
            pipeline=pipeline,
            item_key=f"many-{i}",
            status=Status.AWAITING_SIGNER,
            created_at=start,
            queued_at=start + timedelta(seconds=i),
        )
        for i in range(200)
    )
    other = queued("b", 0)
    take_run()
    assert FeedItemRun.objects.get(status=Status.PUBLISHING).item_key == "many-0"

    with django_assert_max_num_queries(10):
        assert take_run() == other.pk
    with django_assert_max_num_queries(10):
        assert take_run() is None


def test_one_large_post_at_a_time():
    a = queued("a", 3, large=True)
    b = queued("b", 2, large=True)
    c = queued("c", 1)
    first = turns.take(timezone.now())
    assert first is not None
    assert first.work.run_id == a.pk

    assert take_run() == c.pk
    assert take_run() is None
    first.release()
    assert take_run() == b.pk


def test_a_preserved_copy_waits_its_turn_in_age(preserved_copy):
    post = queued("a", 1)
    copy = due_copy("b", 2)

    turn = turns.take(timezone.now())

    assert turn is not None
    assert (turn.work.kind, turn.work.run_id) == ("anchor", copy.pk)
    with mock.patch("permapress_api.auto_publish.anchors.anchor_claimed") as anchor:
        turn.work.send(turn.claimed)
    anchor.assert_called_once_with(copy.pk)
    assert take_run() == post.pk


def test_a_preserved_copy_waits_for_its_account(preserved_copy):
    post = queued("a", 2)
    due_copy("a", 1)
    turn = turns.take(timezone.now())
    assert turn is not None
    assert turn.work.run_id == post.pk

    assert take_run() is None
    turn.release()
    following = turns.take(timezone.now())
    assert following is not None
    assert following.work.kind == "anchor"


def test_a_preserved_copy_of_a_large_run_is_large(preserved_copy):
    queued("a", 2, large=True)
    due_copy("b", 1, large=True)
    take_run()
    assert take_run() is None


def test_no_preserved_copy_is_taken_while_the_flag_is_off(settings):
    settings.PERMAPRESS_ENV = "production"
    due_copy("a", 1)
    assert take_run() is None


def test_an_expired_turn_frees_its_account():
    queued("a", 2)
    second = queued("a", 1)
    now = timezone.now()
    old = turns.take(now)
    assert old is not None

    assert take_run(now + timedelta(seconds=TURN_SECONDS - 1)) is None
    assert take_run(now + timedelta(seconds=TURN_SECONDS)) == second.pk
    assert not PublishTurn.objects.filter(token=old.token).exists()
    assert PublishTurn.objects.count() == 1


def test_release_removes_only_its_own_turn():
    queued("a", 2)
    queued("a", 1)
    now = timezone.now()
    old = turns.take(now)
    new = turns.take(now + timedelta(seconds=TURN_SECONDS))
    assert old is not None
    assert new is not None

    old.release()
    assert PublishTurn.objects.get().token == new.token
    new.release()
    assert not PublishTurn.objects.exists()


def test_a_run_cancelled_during_the_pick_gives_way(monkeypatch):
    first = queued("a", 2)
    second = queued("b", 1)
    real = turns.claim_publish

    def cancelled_first(run_id):
        if run_id == first.pk:
            FeedItemRun.objects.filter(pk=run_id).update(status=Status.HELD)
        return real(run_id)

    monkeypatch.setattr(turns, "claim_publish", cancelled_first)
    assert take_run() == second.pk


def test_a_claim_is_undone_when_its_turn_cannot_be_saved(monkeypatch):
    """No run is ever publishing without a turn."""
    waiting = queued("a", 1)

    def fail(*_args, **_kwargs):
        msg = "no row"
        raise RuntimeError(msg)

    monkeypatch.setattr(PublishTurn, "save", fail)
    with pytest.raises(RuntimeError):
        turns.take(timezone.now())
    waiting.refresh_from_db()
    assert waiting.status == Status.AWAITING_SIGNER


def test_a_run_nobody_can_claim_is_passed_over(monkeypatch):
    """The query still returns the first run after its claim is refused."""
    first = queued("a", 2)
    second = queued("b", 1)
    real = turns.claim_publish
    asked = []

    def refuse_first(run_id):
        asked.append(run_id)
        return None if run_id == first.pk else real(run_id)

    monkeypatch.setattr(turns, "claim_publish", refuse_first)
    assert take_run() == second.pk
    assert take_run() is None
    assert asked == [first.pk, second.pk, first.pk]


def work_from(run_id: int | None, *, exclusive: bool = False, claimed: bool = True):
    return turns.Work(
        kind="other",
        since=timezone.now() - timedelta(hours=1),
        account="0xother",
        payer="0xother",
        large=False,
        run_id=run_id,
        claim=mock.Mock(return_value=claimed),
        send=mock.Mock(),
        exclusive=exclusive,
    )


def test_a_line_that_repeats_refused_work_ends_the_pick(monkeypatch):
    run = queued("a", 1)
    for run_id in (run.pk, None):
        work = work_from(run_id, claimed=False)
        monkeypatch.setattr(turns, "LINES", (lambda _now, _busy, work=work: work,))
        assert turns.take(timezone.now()) is None
        assert work.claim.call_count <= 2  # noqa: PLR2004


def test_exclusive_work_waits_for_the_rest_and_nothing_passes_it(monkeypatch, sent):
    queued("a", 1)
    live = turns.take(timezone.now())
    assert live is not None
    queued("b", 1)
    work = work_from(None, exclusive=True)
    monkeypatch.setattr(turns, "LINES", (*turns.LINES, lambda _now, _busy: work))

    assert turns.take(timezone.now()) is None
    assert turns.wake() == 0
    live.release()
    alone = turns.take(timezone.now())
    assert alone is not None
    assert alone.work is work
    assert turns.free_turns(timezone.now()) == 0
    assert turns.take(timezone.now()) is None


def queued_update(owner: str, minutes_ago: float) -> FeedItemUpdate:
    return FeedItemUpdate.objects.create(
        run=add_run(owner, status=Status.SEALED),
        status=FeedItemUpdate.Status.AWAITING_SIGNER,
        queued_at=timezone.now() - timedelta(minutes=minutes_ago),
        patch={"title": "New"},
    )


def test_an_update_waits_until_nothing_publishes_and_nothing_younger_passes_it(sent):
    """feed-publish's owned address is process-wide while it sends one (0269)."""
    queued("a", 3)
    live = turns.take(timezone.now())
    assert live is not None
    update = queued_update("b", 2)
    queued("c", 1)

    assert turns.take(timezone.now()) is None
    assert turns.wake() == 0
    live.release()
    alone = turns.take(timezone.now())
    assert alone is not None
    assert (alone.work.kind, alone.work.run_id) == ("update", update.run_id)
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.PUBLISHING
    with mock.patch(
        "permapress_api.auto_publish.item_updates.publish_claimed_update",
    ) as publish:
        alone.work.send(alone.claimed)
    publish.assert_called_once_with(update.pk, alone.claimed)


def test_nothing_starts_beside_an_update():
    queued_update("a", 2)
    queued_update("b", 1)
    post = queued("c", 1.5)
    turn = turns.take(timezone.now())
    assert turn is not None
    assert turn.work.kind == "update"

    assert turns.free_turns(timezone.now()) == 0
    assert turns.take(timezone.now()) is None
    turn.release()
    assert take_run() == post.pk


def test_an_update_and_a_post_of_one_account_never_overlap():
    post = queued("a", 2)
    update = queued_update("a", 1)
    first = turns.take(timezone.now())
    assert first is not None
    assert first.work.run_id == post.pk
    assert turns.take(timezone.now()) is None
    first.release()
    assert take_run() == update.run_id


def test_an_update_whose_feed_went_off_while_it_waited_is_passed_over():
    stale = queued_update("a", 10)
    FeedPipeline.objects.filter(pk=stale.run.pipeline_id).update(enabled=False)
    other = queued("b", 1)
    assert take_run() == other.pk
    stale.refresh_from_db()
    assert stale.status == FeedItemUpdate.Status.FAILED


def test_an_update_nobody_can_claim_is_passed_over(monkeypatch):
    queued_update("a", 2)
    second = queued("b", 1)
    monkeypatch.setattr(
        "permapress_api.auto_publish.item_updates.claim_update",
        lambda _pk: None,
    )
    assert take_run() == second.pk


def test_wake_sends_no_more_than_may_start(sent):
    queued("a", 9)
    take_run()
    queued("a", 8)
    assert turns.wake() == 0
    sent.assert_not_called()

    waiting = [queued(owner, 7 - i) for i, owner in enumerate("bcdef")]

    assert turns.wake() == 2  # noqa: PLR2004
    assert [call.kwargs["args"] for call in sent.call_args_list] == [
        [waiting[0].pk],
        [waiting[1].pk],
    ]
    # It claims nothing and takes no turn.
    assert PublishTurn.objects.count() == 1
    assert FeedItemRun.objects.filter(status=Status.PUBLISHING).count() == 1


def test_wake_sends_for_a_copy_that_found_its_account_busy(preserved_copy, sent):
    queued("a", 2)
    copy = due_copy("a", 1)
    turn = turns.take(timezone.now())
    assert turn is not None
    assert turns.wake() == 0

    turn.release()
    assert turns.wake() == 1
    sent.assert_called_once_with(args=[copy.pk], expires=60)


def test_wake_counts_one_large_post(sent):
    queued("a", 3, large=True)
    queued("b", 2, large=True)
    queued("c", 1)
    assert turns.wake() == 2  # noqa: PLR2004


def test_wake_ignores_an_expired_turn(sent):
    PublishTurn.objects.create(
        account=address("a"),
        payer=address("a"),
        kind="post",
        expires_at=timezone.now() - timedelta(seconds=1),
    )
    queued("a", 1)
    assert turns.wake() == 1


def test_a_stale_run_of_a_feed_turned_off_is_held():
    stale = queued("a", 10)
    FeedPipeline.objects.filter(pk=stale.pipeline_id).update(enabled=False)
    other = queued("b", 1)

    assert take_run() == other.pk
    stale.refresh_from_db()
    assert stale.status == Status.HELD


@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="SQLite has no advisory lock. To run it on Postgres: just test-postgres",
)
@pytest.mark.django_db(transaction=True)
def test_ten_workers_at_once_take_three():
    owners = "abcdefghij"
    for owner in owners:
        queued(owner, 1)
    together = threading.Barrier(len(owners), timeout=60)

    def work(_index: int) -> turns.Turn | None:
        try:
            connection.ensure_connection()
            together.wait()
            return turns.take(timezone.now())
        finally:
            connection.close()

    with ThreadPoolExecutor(len(owners)) as pool:
        taken = [t for t in pool.map(work, range(len(owners))) if t is not None]

    assert len(taken) == 3  # noqa: PLR2004
    assert len({t.work.account for t in taken}) == 3  # noqa: PLR2004
    assert set(PublishTurn.objects.values_list("token", flat=True)) == {
        t.token for t in taken
    }
    publishing = FeedItemRun.objects.filter(status=Status.PUBLISHING)
    assert set(publishing.values_list("pk", flat=True)) == {
        t.work.run_id for t in taken
    }


# --- the workers and the sweep ------------------------------------------------------

POST_UID = "0x" + "e" * 64
JANE_UID = "0x" + "d" * 64
PUBLISH = f"{SERVICES}.publish_property_bag"


@pytest.fixture
def sidecar():
    """feed-publish, sealing whatever it is sent; each owner has Premium and a key."""
    cache.clear()
    with (
        mock.patch(f"{SERVICES}.read_block", return_value=100),
        mock.patch(f"{SERVICES}.session_key_for_publish", return_value={}),
        mock.patch(
            PUBLISH,
            return_value={"outcome": "sealed", "seedUid": POST_UID},
        ) as publish,
    ):
        yield publish


def premium(owner: str) -> str:
    wallet = address(owner)
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id=f"cus_{owner}",
        status="active",
    )
    grant = prepare_grant(wallet=wallet, managed_address=MANAGED)
    confirm_grant(
        wallet=wallet,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + "cd" * 32,
    )
    return wallet


def messages(send: mock.Mock) -> list[int]:
    return [call.kwargs["args"][0] for call in send.call_args_list]


def test_a_message_naming_any_run_takes_the_oldest_turn(sidecar, sent):
    premium("a")
    premium("b")
    oldest = queued("a", 2)
    named = queued("b", 1)

    publish_feed_item(named.pk)

    oldest.refresh_from_db()
    named.refresh_from_db()
    assert (oldest.status, named.status) == (Status.SEALED, Status.AWAITING_SIGNER)


def test_a_finished_turn_is_released_and_wakes_the_next(sidecar, sent):
    premium("a")
    first = queued("a", 2)
    second = queued("a", 1)
    open_turns = []
    sent.side_effect = lambda **_: open_turns.append(PublishTurn.objects.count())

    publish_feed_item(first.pk)

    assert not PublishTurn.objects.exists()
    # Released before the message goes, or its worker could find the account busy.
    assert open_turns == [0]
    sent.assert_called_once_with(args=[second.pk], expires=60)


def test_a_turn_is_released_when_the_publish_raises(sidecar, sent):
    premium("a")
    first = queued("a", 2)
    second = queued("a", 1)
    sidecar.side_effect = SoftTimeLimitExceeded()

    publish_feed_item(first.pk)

    first.refresh_from_db()
    assert first.status == Status.FAILED
    assert not PublishTurn.objects.exists()
    assert messages(sent) == [second.pk]


def test_an_error_out_of_the_send_still_releases_and_wakes(sent):
    first = queued("a", 2)
    second = queued("a", 1)

    with (
        mock.patch(f"{SERVICES}.publish_claimed", side_effect=SoftTimeLimitExceeded()),
        pytest.raises(SoftTimeLimitExceeded),
    ):
        publish_feed_item(first.pk)

    assert not PublishTurn.objects.exists()
    assert messages(sent) == [second.pk]


def test_a_release_that_fails_does_not_hide_the_error(sent):
    queued("a", 1)

    with (
        mock.patch(f"{SERVICES}.publish_claimed", side_effect=ValueError("send")),
        mock.patch.object(turns.Turn, "release", side_effect=RuntimeError("release")),
        pytest.raises(ValueError, match="send"),
    ):
        publish_feed_item(0)

    # The turn is left to expire.
    assert PublishTurn.objects.count() == 1


def test_a_stand_in_turn_frees_the_account_for_its_post(sidecar, sent, settings):
    settings.PERMAPRESS_ENV = "staging"
    premium("a")
    pipeline = pipeline_of(
        "a",
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [
                {
                    "sourceId": "creator",
                    "propertyName": "authors",
                    "resolve": "lookup",
                    "lookup": {"entries": []},
                },
            ],
        },
        unassigned_author=UNASSIGNED_AS_STAND_IN,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep1",
        raw_item={"title": "T", "creator": "Jane Doe"},
        property_bag={"title": "T", "publication": "pub-a"},
        stand_ins_to_mint=["Jane Doe"],
        status=Status.AWAITING_SIGNER,
        queued_at=timezone.now(),
    )
    sidecar.side_effect = [
        {"outcome": "sealed", "seedUid": JANE_UID},
        {"outcome": "sealed", "seedUid": POST_UID},
    ]

    with mock.patch(f"{TASKS}.publish_feed_item.delay"):
        publish_feed_item(run.pk)
    assert messages(sent) == [run.pk]
    publish_feed_item(*messages(sent))

    run.refresh_from_db()
    assert (run.status, run.seed_uid) == (Status.SEALED, POST_UID)
    assert StandInMint.objects.get().seed_uid == JANE_UID


def test_the_sweep_wakes_waiting_posts_when_a_turn_is_free(sent):
    queued("a", 20)
    assert take_run() is not None
    waiting = [queued("b", 10), queued("c", 9)]

    counts = run_sweep.sweep(timezone.now())

    assert counts["queued_again"] == 2  # noqa: PLR2004
    assert messages(sent) == [r.pk for r in waiting]


def test_the_sweep_sends_nothing_when_every_turn_is_taken(sent):
    for owner in "abc":
        take(address(owner))
    queued("d", 10)

    assert run_sweep.sweep(timezone.now())["queued_again"] == 0
    sent.assert_not_called()


def test_a_killed_worker_frees_its_account_after_the_window(sidecar, sent):
    premium("a")
    dead = queued("a", 20)
    waiting = queued("a", 10)
    then = timezone.now() - timedelta(seconds=TURN_SECONDS + 1)
    assert turns.take(then) is not None
    FeedItemRun.objects.filter(pk=dead.pk).update(publishing_at=then)

    with mock.patch(f"{TASKS}.settle_publishing_run.apply_async") as settle:
        counts = run_sweep.sweep(timezone.now())

    settle.assert_called_once_with(args=[dead.pk], expires=60)
    assert (counts["asked"], counts["queued_again"]) == (1, 1)
    publish_feed_item(*messages(sent))
    waiting.refresh_from_db()
    assert waiting.status == Status.SEALED
    assert not PublishTurn.objects.exists()
