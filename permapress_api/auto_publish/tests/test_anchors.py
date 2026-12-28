"""The preserved copy of each sealed run (permapress 0264).

feed-publish /anchor is stubbed; its own tests cover how it reads the chain
(services/feed-publish/test/anchor.test.js). These cover the state Django keeps.
"""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import httpx
import pytest
from django.core.management import call_command
from django.utils import timezone
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish import anchors
from permapress_api.auto_publish.anchors import ANCHOR_CLAIM_SECONDS
from permapress_api.auto_publish.anchors import ANCHOR_MAX_TRIES
from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_BATCH
from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_TASK_NAME
from permapress_api.auto_publish.anchors import anchor_run
from permapress_api.auto_publish.anchors import claim
from permapress_api.auto_publish.anchors import requeue
from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.grants import revoke_grant_local
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishTurn
from permapress_api.auto_publish.publish_client import anchor_publish
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.tasks import anchor_feed_item
from permapress_api.auto_publish.tasks import sweep_anchors
from permapress_api.billing.models import Subscription

WALLET = "0x0000000000000000000000000000000000000003"
MANAGED = "0x00000000000000000000000000000000000000bb"
OTHER_MANAGED = "0x00000000000000000000000000000000000000cc"
SEED_UID = "0x" + ("11" * 32)
ANCHOR_UID = "0x" + ("a1" * 32)
BLOCK = 900
RESUME = {"tagmanifestSha256": "ab" * 32, "transactions": {"bagit.txt": "tx-1"}}

ANCHOR = "permapress_api.auto_publish.anchors.anchor_publish"
PUBLISH = "permapress_api.auto_publish.services.publish_property_bag"
QUEUE_POST = "permapress_api.auto_publish.tasks.publish_feed_item.apply_async"
QUEUE_ANCHOR = "permapress_api.auto_publish.tasks.anchor_feed_item.delay"
QUEUE_ANCHOR_ASYNC = "permapress_api.auto_publish.tasks.anchor_feed_item.apply_async"

Status = FeedItemRun.AnchorStatus


@pytest.fixture
def staging(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_anchor_test",
        stripe_subscription_id="sub_anchor_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    grant = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    confirm_grant(
        wallet=WALLET,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + ("cd" * 32),
    )
    return WALLET


_pipeline_count = 0


def _pipeline(wallet: str, **fields) -> FeedPipeline:
    global _pipeline_count  # noqa: PLW0603
    _pipeline_count += 1
    return FeedPipeline.objects.create(
        publication_seed_uid=f"pub-anchor-{_pipeline_count}",
        wallet_address=wallet,
        feed_url="https://example.com/rss",
        mapping_document={"version": 1, "sourceKind": "rss", "mappings": []},
        enabled=True,
        **fields,
    )


def _sealed_run(wallet: str, pipeline: FeedPipeline | None = None, **fields):
    fields.setdefault("anchor_status", Status.PENDING)
    fields.setdefault("anchor_next_at", timezone.now() - timedelta(seconds=1))
    fields.setdefault("nonce_sender", MANAGED)
    return FeedItemRun.objects.create(
        pipeline=pipeline or _pipeline(wallet),
        item_key=f"ep-{FeedItemRun.objects.count()}",
        status=FeedItemRun.Status.SEALED,
        seed_uid=SEED_UID,
        nonce_from_block=BLOCK,
        **fields,
    )


def _anchored() -> dict:
    return {
        "outcome": "anchored",
        "anchorUid": ANCHOR_UID,
        "manifestTx": "manifest-tx",
        "coveredUntil": 1_795_000_000,
        "alreadyAnchored": False,
    }


def _minutes_until(run: FeedItemRun) -> float:
    return (run.anchor_next_at - timezone.now()).total_seconds() / 60


# —— The nudge ——


@pytest.mark.django_db
def test_a_seal_marks_the_anchor_pending_and_queues_one_try(
    wallet: str,
    staging,
    django_capture_on_commit_callbacks,
) -> None:
    run = FeedItemRun.objects.create(
        pipeline=_pipeline(wallet),
        item_key="ep1",
        status=FeedItemRun.Status.AWAITING_SIGNER,
        property_bag={"title": "T", "slug": "t", "html": "<p>T</p>"},
    )
    with (
        mock.patch(PUBLISH, return_value={"outcome": "sealed", "seedUid": SEED_UID}),
        mock.patch(QUEUE_ANCHOR) as queue,
        django_capture_on_commit_callbacks(execute=True),
    ):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.anchor_status == Status.PENDING
    assert run.anchor_next_at <= timezone.now()
    queue.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_with_the_flag_off_a_seal_leaves_no_anchor(
    wallet: str,
    settings,
    django_capture_on_commit_callbacks,
) -> None:
    settings.PERMAPRESS_ENV = "production"
    run = FeedItemRun.objects.create(
        pipeline=_pipeline(wallet),
        item_key="ep1",
        status=FeedItemRun.Status.AWAITING_SIGNER,
        property_bag={"title": "T", "slug": "t", "html": "<p>T</p>"},
    )
    with (
        mock.patch(PUBLISH, return_value={"outcome": "sealed", "seedUid": SEED_UID}),
        mock.patch(QUEUE_ANCHOR) as queue,
        django_capture_on_commit_callbacks(execute=True),
    ):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.anchor_status == Status.NONE
    queue.assert_not_called()


# —— One try ——


@pytest.mark.django_db
def test_only_one_claim_sends(wallet: str) -> None:
    run = _sealed_run(wallet)
    now = timezone.now()
    assert claim(run.id, now)
    assert not claim(run.id, now)
    run.refresh_from_db()
    assert run.anchor_next_at >= now + timedelta(seconds=ANCHOR_CLAIM_SECONDS)
    with mock.patch(ANCHOR) as send:
        anchor_run(run.id)
    send.assert_not_called()


@pytest.mark.django_db
def test_an_anchor_message_from_the_old_code_still_works(wallet: str, staging) -> None:
    """``anchor_feed_item(run_id)`` takes a turn, and a repeat sends nothing."""
    run = _sealed_run(wallet)
    open_turns: list[tuple[str, int]] = []

    def anchor(**_kwargs):
        open_turns.extend(PublishTurn.objects.values_list("kind", "run_id"))
        return _anchored()

    with (
        mock.patch(ANCHOR, side_effect=anchor) as send,
        mock.patch(QUEUE_POST),
    ):
        anchor_feed_item(run.id)
        anchor_feed_item(run.id)

    send.assert_called_once()
    assert open_turns == [("anchor", run.id)]
    assert not PublishTurn.objects.exists()
    run.refresh_from_db()
    assert run.anchor_status == Status.ANCHORED


@pytest.mark.django_db
def test_an_anchor_is_recorded_and_the_run_is_untouched(wallet: str) -> None:
    run = _sealed_run(wallet, anchor_resume=RESUME)
    with mock.patch(ANCHOR, return_value=_anchored()) as send:
        anchor_run(run.id)
    kwargs = send.call_args.kwargs
    assert kwargs["seed_uid"] == SEED_UID
    assert kwargs["managed_address"] == MANAGED
    assert kwargs["nonce_key"] == f"run:{run.id}:1"
    assert kwargs["from_block"] == BLOCK
    assert kwargs["resume_from"] == RESUME
    assert kwargs["anchor_try"] == 1
    run.refresh_from_db()
    assert run.anchor_status == Status.ANCHORED
    assert run.anchor_uid == ANCHOR_UID
    assert run.anchor_resume is None
    assert run.anchor_next_at is None
    assert run.status == FeedItemRun.Status.SEALED
    assert run.error == ""


def _try(run: FeedItemRun, answer=None, side_effect=None) -> FeedItemRun:
    FeedItemRun.objects.filter(pk=run.pk).update(
        anchor_next_at=timezone.now() - timedelta(seconds=1),
    )
    with mock.patch(ANCHOR, return_value=answer, side_effect=side_effect):
        anchor_run(run.id)
    run.refresh_from_db()
    return run


@pytest.mark.django_db
def test_retries_back_off_then_give_up(wallet: str) -> None:
    run = _sealed_run(wallet)
    waits = []
    for _ in range(6):
        run = _try(run, {"outcome": "retry", "code": "not_synced"})
        waits.append(round(_minutes_until(run)))
    assert waits == [1, 2, 5, 15, 60, 60]
    assert run.anchor_status == Status.PENDING
    assert run.anchor_error == "not_synced"
    while run.anchor_tries < ANCHOR_MAX_TRIES:
        run = _try(run, {"outcome": "retry", "code": "not_synced"})
    assert run.anchor_status == Status.GAVE_UP
    assert run.anchor_next_at is None
    assert run.status == FeedItemRun.Status.SEALED


@pytest.mark.django_db
def test_an_interrupted_anchor_keeps_its_resume_and_waits_five_minutes(
    wallet: str,
) -> None:
    run = _try(
        _sealed_run(wallet),
        {"outcome": "retry", "code": "ARCHIVE_ANCHOR_INTERRUPTED", "resume": RESUME},
    )
    assert run.anchor_tries == 1
    assert run.anchor_resume == RESUME
    assert _minutes_until(run) >= 4.9  # noqa: PLR2004
    # A later retry with no resume keeps the one it has.
    run = _try(run, {"outcome": "retry", "code": "chain_unavailable"})
    assert run.anchor_resume == RESUME


@pytest.mark.django_db
def test_a_timeout_retries_after_five_minutes_and_leaves_the_run(wallet: str) -> None:
    run = _try(_sealed_run(wallet), side_effect=httpx.ReadTimeout("timed out"))
    assert run.anchor_status == Status.PENDING
    assert run.anchor_tries == 1
    assert run.anchor_error == "timed out"
    assert _minutes_until(run) >= 4.9  # noqa: PLR2004
    assert run.status == FeedItemRun.Status.SEALED
    assert run.error == ""


@pytest.mark.django_db
def test_unpublished_stops(wallet: str) -> None:
    run = _try(_sealed_run(wallet), {"outcome": "stopped", "reason": "unpublished"})
    assert run.anchor_status == Status.STOPPED
    assert run.anchor_error == "unpublished"
    assert run.anchor_next_at is None


@pytest.mark.django_db
def test_a_key_the_signer_no_longer_has_stops(wallet: str) -> None:
    run = _try(_sealed_run(wallet), {"outcome": "stopped", "reason": "key_gone"})
    assert run.anchor_status == Status.STOPPED
    assert run.anchor_error == "key_gone"
    assert run.anchor_next_at is None


@pytest.mark.django_db
def test_each_try_names_its_number_for_the_signer(wallet: str) -> None:
    run = _try(_sealed_run(wallet), {"outcome": "retry", "code": "not_synced"})
    FeedItemRun.objects.filter(pk=run.pk).update(
        anchor_next_at=timezone.now() - timedelta(seconds=1),
    )
    with mock.patch(ANCHOR, return_value=_anchored()) as send:
        anchor_run(run.id)
    assert send.call_args.kwargs["anchor_try"] == 2  # noqa: PLR2004


@pytest.mark.django_db
def test_over_the_signers_budget_waits_for_the_next_clock_hour(wallet: str) -> None:
    run = _sealed_run(wallet)
    now = timezone.now()
    run = _try(run, {"outcome": "retry", "code": "KEY_SIGNER_BUDGET", "error": "x"})
    next_hour = now.replace(minute=0, second=0, microsecond=0) + timedelta(hours=1)
    assert run.anchor_status == Status.PENDING
    assert run.anchor_error == "KEY_SIGNER_BUDGET"
    assert run.anchor_tries == 1
    assert run.anchor_next_at is not None
    assert run.anchor_next_at >= next_hour


def test_the_next_clock_hour() -> None:
    next_clock_hour = anchors._next_clock_hour  # noqa: SLF001
    at = timezone.now().replace(hour=10, minute=59, second=59, microsecond=1)
    eleven = at.replace(hour=11, minute=0, second=0, microsecond=0)
    assert next_clock_hour(at) == eleven
    assert next_clock_hour(eleven) == eleven + timedelta(hours=1)


@pytest.mark.django_db
def test_a_signer_refusal_stops_until_requeued(wallet: str) -> None:
    run = _try(
        _sealed_run(wallet),
        {"outcome": "stopped", "reason": "signer_refused", "rule": "policy_call"},
    )
    assert run.anchor_status == Status.STOPPED
    assert run.anchor_error == "signer_refused"
    assert run.anchor_next_at is None
    requeue(FeedItemRun.objects.filter(pk=run.pk))
    run.refresh_from_db()
    assert run.anchor_status == Status.PENDING


@pytest.mark.django_db
def test_an_inactive_grant_waits_and_sends_nothing(wallet: str) -> None:
    revoke_grant_local(wallet=wallet)
    run = _sealed_run(wallet)
    with mock.patch(ANCHOR) as send:
        anchor_run(run.id)
    send.assert_not_called()
    run.refresh_from_db()
    assert run.anchor_status == Status.PENDING
    assert run.anchor_error == "grant_inactive"
    assert run.anchor_tries == 1


@pytest.mark.django_db
def test_a_grant_on_another_account_stops(wallet: str) -> None:
    run = _sealed_run(wallet, nonce_sender=OTHER_MANAGED)
    with mock.patch(ANCHOR) as send:
        anchor_run(run.id)
    send.assert_not_called()
    run.refresh_from_db()
    assert run.anchor_status == Status.STOPPED
    assert run.anchor_error == "attester_changed"


# —— The sweep ——


@pytest.mark.django_db
def test_the_sweep_queues_only_due_pending_runs_on_this_chain(
    wallet: str,
    staging,
) -> None:
    now = timezone.now()
    late = _sealed_run(wallet, anchor_next_at=now - timedelta(minutes=10))
    due = _sealed_run(wallet, anchor_next_at=now - timedelta(minutes=1))
    _sealed_run(wallet, anchor_next_at=now + timedelta(minutes=1))
    _sealed_run(wallet, anchor_status=Status.ANCHORED)
    _sealed_run(wallet, anchor_status=Status.NONE, anchor_next_at=None)
    _sealed_run(wallet, pipeline=_pipeline(wallet, chain_id=1))
    with mock.patch(QUEUE_ANCHOR_ASYNC) as queue:
        assert sweep_anchors() == 2  # noqa: PLR2004
    assert [c.kwargs["args"] for c in queue.call_args_list] == [[late.id], [due.id]]


@pytest.mark.django_db
def test_the_sweep_is_bounded(wallet: str, staging) -> None:
    pipeline = _pipeline(wallet)
    for _ in range(ANCHOR_SWEEP_BATCH + 1):
        _sealed_run(wallet, pipeline=pipeline)
    with mock.patch(QUEUE_ANCHOR_ASYNC) as queue:
        assert sweep_anchors() == ANCHOR_SWEEP_BATCH
    assert queue.call_count == ANCHOR_SWEEP_BATCH


@pytest.mark.django_db
def test_the_sweep_does_nothing_with_the_flag_off(wallet: str, settings) -> None:
    settings.PERMAPRESS_ENV = "production"
    _sealed_run(wallet)
    with mock.patch(QUEUE_ANCHOR_ASYNC) as queue:
        assert sweep_anchors() == 0
    queue.assert_not_called()


# —— Admin requeue and setup ——


@pytest.mark.django_db
def test_requeue_restarts_stopped_and_given_up_anchors_only(wallet: str) -> None:
    pipeline = _pipeline(wallet)
    stopped = _sealed_run(
        wallet,
        pipeline,
        anchor_status=Status.STOPPED,
        anchor_tries=3,
    )
    gave_up = _sealed_run(
        wallet,
        pipeline,
        anchor_status=Status.GAVE_UP,
        anchor_tries=24,
    )
    done = _sealed_run(wallet, pipeline, anchor_status=Status.ANCHORED, anchor_uid="x")
    assert requeue(FeedItemRun.objects.all()) == 2  # noqa: PLR2004
    for run in (stopped, gave_up):
        run.refresh_from_db()
        assert run.anchor_status == Status.PENDING
        assert run.anchor_tries == 0
        assert run.anchor_next_at <= timezone.now()
    done.refresh_from_db()
    assert done.anchor_status == Status.ANCHORED


@pytest.mark.django_db
def test_deploy_setup_schedules_the_sweep_once() -> None:
    call_command("deploy_setup")
    call_command("deploy_setup")
    task = PeriodicTask.objects.get(name=ANCHOR_SWEEP_TASK_NAME)
    assert task.task == "permapress_api.auto_publish.tasks.sweep_anchors"
    assert task.interval.every == anchors.ANCHOR_SWEEP_MINUTES
    assert task.interval.period == "minutes"
    assert task.enabled


# —— The client ——


def test_the_client_returns_each_outcome_and_raises_otherwise(settings) -> None:
    settings.CHAIN_ID = 11155420
    sent: list[dict] = []

    def answer(status: int, body: dict):
        def handler(request: httpx.Request) -> httpx.Response:
            sent.append(__import__("json").loads(request.content))
            return httpx.Response(status, json=body)

        return handler

    def call(status: int, body: dict, **extra):
        transport = httpx.MockTransport(answer(status, body))
        real = httpx.Client
        with mock.patch(
            "permapress_api.auto_publish.publish_client.httpx.Client",
            lambda **kw: real(transport=transport, **kw),
        ):
            return anchor_publish(
                seed_uid=SEED_UID,
                managed_address=MANAGED,
                session_key={"sessionKeyPrivateKey": "0x" + "01" * 32},
                nonce_key="run:7:1",
                from_block=BLOCK,
                **extra,
            )

    assert call(200, _anchored())["anchorUid"] == ANCHOR_UID
    assert (
        call(200, {"outcome": "retry", "code": "x"}, resume_from=RESUME)["code"] == "x"
    )
    assert sent[-1]["resumeFrom"] == RESUME
    assert sent[-1]["chainId"] == settings.CHAIN_ID
    assert "resumeFrom" not in sent[0]
    assert "anchorTry" not in sent[0]
    call(200, _anchored(), anchor_try=3)
    assert sent[-1]["anchorTry"] == 3  # noqa: PLR2004
    with pytest.raises(RuntimeError, match="boom"):
        call(500, {"error": "boom"})
    with pytest.raises(RuntimeError, match="no outcome"):
        call(200, {"outcome": "sealed"})
