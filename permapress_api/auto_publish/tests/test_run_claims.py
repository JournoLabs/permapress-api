"""A worker owns a run only while its claim on it holds.

SQLite has one connection here, so each race is driven by making the other side's
calls from inside this side's work.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status as http
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.run_claims import claim_mapping
from permapress_api.auto_publish.run_claims import claim_publish
from permapress_api.auto_publish.services import RetryRefusedError
from permapress_api.auto_publish.services import cancel_run
from permapress_api.auto_publish.services import has_run_in_flight
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.services import release_held_author
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.tests.conftest import CHAIN_BLOCK
from permapress_api.auto_publish.tests.conftest import MANAGED
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
WALLET = "0x00000000000000000000000000000000000000d1"
PUB_UID = "pub-claims"
SEED_UID = "0x" + "11" * 32
TX = "0x" + "aa" * 32
USED_BLOCK = 900
BAG = {"title": "T", "slug": "t", "html": "<p>T</p>", "publication": PUB_UID}
SERVICES = "permapress_api.auto_publish.services"
TASKS = "permapress_api.auto_publish.tasks"
SEALED = {"outcome": "sealed", "seedUid": SEED_UID}


@pytest.fixture
def pipeline() -> FeedPipeline:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_claims",
        status="active",
    )
    make_grant(WALLET)
    return FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid=PUB_UID,
        feed_url="https://example.com/rss",
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [{"sourceId": "rss-title", "propertyName": "title"}],
        },
        enabled=True,
    )


@pytest.fixture(autouse=True)
def session_key():
    with mock.patch(f"{SERVICES}.session_key_for_publish", return_value={}):
        yield


@pytest.fixture
def remap():
    with mock.patch(f"{TASKS}.map_feed_item.delay") as delay:
        yield delay


@pytest.fixture
def queue():
    with mock.patch(f"{TASKS}.publish_feed_item.delay") as delay:
        yield delay


@pytest.fixture
def compose():
    with mock.patch(
        f"{SERVICES}.compose_property_bag",
        side_effect=lambda *_a, **_k: dict(BAG),
    ) as compose:
        yield compose


@pytest.fixture
def publish():
    with mock.patch(f"{SERVICES}.publish_property_bag", return_value=SEALED) as send:
        yield send


def make_run(pipeline, status=Status.DETECTED, **fields) -> FeedItemRun:
    fields.setdefault("property_bag", BAG)
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=fields.pop("item_key", "ep1"),
        item_title="T",
        raw_item={"title": "T"},
        status=status,
        **fields,
    )


def fail(run: FeedItemRun, error: str = "Swept") -> None:
    """What another process does to a run whose worker it takes for dead."""
    FeedItemRun.objects.filter(pk=run.pk).update(status=Status.FAILED, error=error)


def fail_then(run: FeedItemRun, value):
    fail(run)
    return value


# —— Mapping ——


@pytest.mark.parametrize(
    "state",
    [
        Status.HELD,
        Status.FAILED,
        Status.SKIPPED,
        Status.SEALED,
        Status.AWAITING_SIGNER,
        Status.PUBLISHING,
        Status.MAPPED,
    ],
)
def test_a_late_map_message_leaves_the_run_alone(pipeline, queue, compose, state):
    run = make_run(pipeline, state)
    map_run(run.pk)
    run.refresh_from_db()
    assert run.status == state
    queue.assert_not_called()


def test_a_run_reads_mapped_while_a_worker_maps_it(pipeline, queue, compose):
    run = make_run(pipeline)
    seen = []

    def look(*_a, **_k):
        saved = FeedItemRun.objects.get(pk=run.pk)
        seen.append((saved.status, saved.queued_at is not None))
        return dict(BAG)

    compose.side_effect = look
    map_run(run.pk)
    assert seen == [(Status.MAPPED, True)]


def test_a_second_map_during_the_first_queues_nothing(pipeline, queue, compose):
    run = make_run(pipeline)

    def second(*_a, **_k):
        compose.side_effect = lambda *_a, **_k: dict(BAG)
        map_run(run.pk)
        return dict(BAG)

    compose.side_effect = second
    map_run(run.pk)
    queue.assert_called_once_with(run.pk)
    run.refresh_from_db()
    assert run.status == Status.AWAITING_SIGNER


@pytest.mark.parametrize("ends", ["mapped", "raises"])
def test_a_map_that_outlived_its_claim_writes_nothing(
    pipeline,
    queue,
    compose,
    remap,
    ends,
):
    run = make_run(pipeline)

    def swept_and_tried_again(*_a, **_k):
        fail(run)
        retry_run(FeedItemRun.objects.get(pk=run.pk))
        if ends == "raises":
            msg = "sidecar gone"
            raise RuntimeError(msg)
        return dict(BAG)

    compose.side_effect = swept_and_tried_again
    map_run(run.pk)
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.DETECTED, "")
    queue.assert_not_called()


# —— Publishing ——


def test_a_claim_lost_before_the_send_sends_nothing(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER, nonce_from_block=USED_BLOCK)
    FeedItemRun.objects.filter(pk=run.pk).update(nonce_sender=MANAGED)
    with mock.patch(
        f"{SERVICES}.session_key_for_publish",
        side_effect=lambda _g: fail_then(run, {}),
    ):
        publish_run(run.pk)
    publish.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, "Swept")


def test_a_claim_lost_while_the_block_is_read_saves_no_block(
    pipeline,
    publish,
    chain_block,
):
    run = make_run(pipeline, Status.AWAITING_SIGNER)
    chain_block.side_effect = lambda: fail_then(run, CHAIN_BLOCK)
    publish_run(run.pk)
    publish.assert_not_called()
    run.refresh_from_db()
    assert run.nonce_from_block is None
    assert run.nonce_sender == ""


def test_a_send_that_raises_after_a_recorded_seal_leaves_it_sealed(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER)

    def sealed_meanwhile(**_k):
        FeedItemRun.objects.filter(pk=run.pk).update(
            status=Status.SEALED,
            seed_uid=SEED_UID,
        )
        msg = "timed out"
        raise RuntimeError(msg)

    publish.side_effect = sealed_meanwhile
    publish_run(run.pk)
    run.refresh_from_db()
    assert (run.status, run.seed_uid, run.error) == (Status.SEALED, SEED_UID, "")


def test_a_seal_is_recorded_after_the_claim_is_lost(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER)
    publish.side_effect = lambda **_k: fail_then(run, SEALED)
    publish_run(run.pk)
    run.refresh_from_db()
    assert (run.status, run.seed_uid, run.error) == (Status.SEALED, SEED_UID, "")


def test_a_seal_already_recorded_is_not_recorded_twice(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER)

    def sealed_meanwhile(**_k):
        FeedItemRun.objects.filter(pk=run.pk).update(
            status=Status.SEALED,
            seed_uid=SEED_UID,
        )
        return SEALED

    publish.side_effect = sealed_meanwhile
    with mock.patch(f"{SERVICES}.mark_pending") as anchor:
        publish_run(run.pk)
    anchor.assert_not_called()


def test_two_readers_of_one_revert_raise_the_try_once(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER)

    def raised_meanwhile(**_k):
        FeedItemRun.objects.filter(pk=run.pk).update(
            status=Status.FAILED,
            publish_try=2,
            nonce_from_block=None,
            nonce_sender="",
        )
        return {"outcome": "reverted", "transactionHash": TX}

    publish.side_effect = raised_meanwhile
    publish_run(run.pk)
    publish.assert_called_once()
    run.refresh_from_db()
    assert run.publish_try == 2  # noqa: PLR2004
    assert run.status == Status.FAILED


def test_a_repeated_publish_message_does_nothing(pipeline, publish):
    run = make_run(pipeline, Status.AWAITING_SIGNER)

    def again(**_k):
        publish_run(run.pk)
        return SEALED

    publish.side_effect = again
    publish_run(run.pk)
    publish.assert_called_once()


def test_a_claim_holds_until_the_run_is_claimed_again(pipeline):
    run = make_run(pipeline, Status.AWAITING_SIGNER)
    first = claim_publish(run.pk)
    assert first is not None
    assert first.held()
    FeedItemRun.objects.filter(pk=run.pk).update(
        publishing_at=first.at + timedelta(seconds=1),
    )
    assert not first.held()
    assert not first.write(run, error="late")
    assert run.error == ""
    assert claim_mapping(run.pk) is None


# —— Try again ——


def test_two_retries_from_one_stale_read_queue_one_map(pipeline, remap):
    run = make_run(pipeline, Status.FAILED)
    first = FeedItemRun.objects.select_related("pipeline").get(pk=run.pk)
    second = FeedItemRun.objects.select_related("pipeline").get(pk=run.pk)
    retry_run(first)
    with pytest.raises(RetryRefusedError, match="Only a held or failed item"):
        retry_run(second)
    remap.assert_called_once_with(run.pk)


def test_the_second_of_two_presses_gets_a_409(pipeline, remap):
    run = make_run(pipeline, Status.FAILED)
    url = f"/api/auto-publish/pipelines/{pipeline.pk}/runs/{run.pk}/retry"
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        codes = [
            APIClient().post(url, HTTP_AUTHORIZATION="Bearer x").status_code
            for _ in range(2)
        ]
    assert codes == [http.HTTP_200_OK, http.HTTP_409_CONFLICT]
    remap.assert_called_once_with(run.pk)


def test_a_stale_retry_keeps_the_bag_of_a_run_sent_since(pipeline, remap):
    """The bag names the publication a send went to; only a run never sent drops it."""
    run = make_run(pipeline, Status.FAILED)
    stale = FeedItemRun.objects.select_related("pipeline").get(pk=run.pk)
    FeedItemRun.objects.filter(pk=run.pk).update(
        nonce_from_block=USED_BLOCK,
        nonce_sender=MANAGED,
    )
    with pytest.raises(RetryRefusedError):
        retry_run(stale)
    run.refresh_from_db()
    assert run.property_bag == BAG
    assert run.status == Status.FAILED


def test_a_retry_never_skips_a_run_that_moved(pipeline, remap):
    pipeline.publish_when = {
        "join": "all",
        "conditions": [{"field": "rss-title", "op": "is", "value": "Nothing"}],
    }
    pipeline.save()
    run = make_run(pipeline, Status.FAILED)
    stale = FeedItemRun.objects.select_related("pipeline").get(pk=run.pk)
    FeedItemRun.objects.filter(pk=run.pk).update(status=Status.PUBLISHING)
    with pytest.raises(RetryRefusedError):
        retry_run(stale)
    run.refresh_from_db()
    assert run.status == Status.PUBLISHING


def test_a_retry_of_an_old_feed_run_counts_as_moved_recently(pipeline, remap):
    old = timezone.now() - timedelta(days=3)
    run = make_run(pipeline, Status.FAILED, created_at=old, queued_at=old)
    assert not has_run_in_flight(pipeline)
    retry_run(run)
    assert has_run_in_flight(pipeline)


def test_release_skips_a_run_that_moved_meanwhile(pipeline, remap):
    pipeline.mapping_document["mappings"].append(
        {
            "sourceId": "rss-author",
            "propertyName": "authors",
            "resolve": "lookup",
            "lookup": {"entries": []},
        },
    )
    pipeline.save()
    runs = [
        make_run(pipeline, Status.HELD, item_key=key, held_author="Ada")
        for key in ("a", "b")
    ]
    moved = runs[0]

    def first_moves(run):
        if run.pk == moved.pk:
            fail_to = {"status": Status.PUBLISHING}
            FeedItemRun.objects.filter(pk=moved.pk).update(**fail_to)
        return retry_run(run)

    held = mock.Mock(held=False, parts=["Ada"])
    with (
        mock.patch(f"{SERVICES}.item_author", return_value=held),
        mock.patch(f"{SERVICES}.retry_run", side_effect=first_moves),
    ):
        released = release_held_author(pipeline, "Ada")
    assert [r.pk for r in released] == [runs[1].pk]
    remap.assert_called_once_with(runs[1].pk)
    moved.refresh_from_db()
    assert moved.status == Status.PUBLISHING


def test_cancel_beats_a_map_message_that_comes_after(pipeline, queue, compose):
    run = cancel_run(make_run(pipeline, Status.AWAITING_SIGNER))
    map_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.HELD
    queue.assert_not_called()


# —— The message goes out once the run is committed ——
# Requests run in one transaction, and a worker that gets the message before the
# commit reads the run as it was, claims nothing and uses the message up.


def call(path: str, body: dict | None = None):
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        return APIClient().post(
            f"/api/auto-publish/pipelines/{path}",
            body or {},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


def test_try_again_sends_its_message_after_the_commit(
    pipeline,
    remap,
    django_capture_on_commit_callbacks,
):
    run = make_run(pipeline, Status.FAILED)
    with django_capture_on_commit_callbacks(execute=True):
        res = call(f"{pipeline.pk}/runs/{run.pk}/retry")
        assert res.status_code == http.HTTP_200_OK
        remap.assert_not_called()
    remap.assert_called_once_with(run.pk)


def test_release_sends_its_messages_after_the_commit(
    pipeline,
    remap,
    django_capture_on_commit_callbacks,
):
    runs = [
        make_run(pipeline, Status.HELD, item_key=key, held_author="Ada")
        for key in ("a", "b")
    ]
    with (
        mock.patch(f"{SERVICES}.item_author") as author,
        django_capture_on_commit_callbacks(execute=True),
    ):
        author.return_value.held = False
        author.return_value.parts = []
        res = call(f"{pipeline.pk}/release", {"heldAuthor": "Ada"})
        assert res.status_code == http.HTTP_200_OK
        remap.assert_not_called()
    assert [c.args[0] for c in remap.call_args_list] == [r.pk for r in runs]


def test_check_now_sends_its_messages_after_the_commit(
    pipeline,
    remap,
    django_capture_on_commit_callbacks,
):
    item = {"title": "One", "guid": "https://example.com/one"}
    with (
        mock.patch(f"{SERVICES}.fetch_feed_xml", return_value="<rss/>"),
        mock.patch(f"{SERVICES}.parse_feed_xml", return_value=[item]),
        django_capture_on_commit_callbacks(execute=True),
    ):
        res = call(f"{pipeline.pk}/check")
        assert res.status_code == http.HTTP_200_OK
        remap.assert_not_called()
    remap.assert_called_once_with(FeedItemRun.objects.get().pk)


def test_a_broker_that_is_down_leaves_the_run_to_the_sweep(
    pipeline,
    remap,
    django_capture_on_commit_callbacks,
):
    remap.side_effect = OSError("broker down")
    run = make_run(pipeline, Status.FAILED)
    with django_capture_on_commit_callbacks(execute=True):
        assert (
            call(f"{pipeline.pk}/runs/{run.pk}/retry").status_code == http.HTTP_200_OK
        )
    run.refresh_from_db()
    assert run.status == Status.DETECTED
