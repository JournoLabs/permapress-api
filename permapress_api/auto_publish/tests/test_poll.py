"""Beat polls each feed in its own task, claiming the slot Check now uses (0152)."""

from __future__ import annotations

import logging
from datetime import timedelta
from unittest import mock

import httpx
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from django.core.management import call_command
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import services
from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.tasks import poll_all_feed_pipelines
from permapress_api.auto_publish.tasks import poll_feed_pipeline
from permapress_api.billing.models import Subscription

OP_SEPOLIA = 11155420
FORK = 31337
WALLET = "0x0000000000000000000000000000000000000001"
NEW_ITEM = {"title": "New", "guid": "urn:new:1", "content:encoded": "<p>New</p>"}


@pytest.fixture(autouse=True)
def _default_chain(settings) -> None:
    settings.CHAIN_ID = OP_SEPOLIA


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_poll_test",
        stripe_subscription_id="sub_poll_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


@pytest.fixture
def fetch():
    with mock.patch(
        "permapress_api.auto_publish.services.fetch_feed_xml",
        return_value="<rss/>",
    ) as fetched:
        yield fetched


@pytest.fixture(autouse=True)
def parse():
    with mock.patch(
        "permapress_api.auto_publish.services.parse_feed_xml",
        return_value=[NEW_ITEM],
    ) as parsed:
        yield parsed


@pytest.fixture(autouse=True)
def map_delay():
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay:
        yield delay


def _pipeline(wallet: str, *, chain_id: int | None = None, **extra) -> FeedPipeline:
    fields = {
        "publication_seed_uid": "pub-seed-uid-poll",
        "wallet_address": wallet,
        "feed_url": "https://example.com/rss",
        "mapping_document": {"version": 1, "mappings": []},
        "enabled": True,
        **extra,
    }
    if chain_id is not None:
        fields["chain_id"] = chain_id
    return FeedPipeline.objects.create(**fields)


@pytest.mark.django_db
def test_poll_feed_pipeline_polls_and_claims(premium_wallet: str, fetch) -> None:
    p = _pipeline(premium_wallet)
    assert poll_feed_pipeline(p.id) == 1
    p.refresh_from_db()
    assert p.last_polled_at is not None
    assert p.last_error == ""
    fetch.assert_called_once()


@pytest.mark.django_db
def test_poll_feed_pipeline_skips_inside_cooldown(premium_wallet: str, fetch) -> None:
    p = _pipeline(
        premium_wallet,
        last_polled_at=timezone.now() - timedelta(seconds=30),
    )
    assert poll_feed_pipeline(p.id) == 0
    fetch.assert_not_called()


@pytest.mark.django_db
def test_poll_feed_pipeline_skips_turned_off(premium_wallet: str, fetch) -> None:
    p = _pipeline(premium_wallet, enabled=False)
    assert poll_feed_pipeline(p.id) == 0
    fetch.assert_not_called()


@pytest.mark.django_db
def test_poll_feed_pipeline_skips_deleted(premium_wallet: str, fetch, caplog) -> None:
    p = _pipeline(premium_wallet)
    pipeline_id = p.id
    p.delete()
    with caplog.at_level(logging.INFO):
        assert poll_feed_pipeline(pipeline_id) == 0
    fetch.assert_not_called()
    assert not [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.django_db
def test_poll_feed_pipeline_skips_other_chain(premium_wallet: str, fetch) -> None:
    p = _pipeline(premium_wallet, chain_id=FORK)
    assert poll_feed_pipeline(p.id) == 0
    fetch.assert_not_called()


@pytest.mark.django_db
def test_poll_feed_pipeline_too_slow_sets_readable_error(
    premium_wallet: str,
    fetch,
) -> None:
    fetch.side_effect = SoftTimeLimitExceeded()
    p = _pipeline(premium_wallet)
    assert poll_feed_pipeline(p.id) == 0
    p.refresh_from_db()
    assert p.last_error == "The feed took more than 90 seconds to read."


@pytest.mark.django_db
def test_poll_feed_pipeline_failure_returns_zero(premium_wallet: str, fetch) -> None:
    fetch.side_effect = httpx.ConnectError("refused")
    p = _pipeline(premium_wallet)
    assert poll_feed_pipeline(p.id) == 0
    p.refresh_from_db()
    assert "refused" in p.last_error


@pytest.mark.django_db
def test_a_failed_poll_is_logged_once(premium_wallet: str, fetch, caplog) -> None:
    fetch.side_effect = httpx.ConnectError("refused")
    p = _pipeline(premium_wallet)
    with caplog.at_level(logging.INFO):
        assert poll_feed_pipeline(p.id) == 0
    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert [r.name for r in errors] == ["permapress_api.auto_publish.services"]
    assert errors[0].exc_info


@pytest.mark.django_db
def test_a_poll_that_runs_out_of_time_writes_one_error_and_logs_a_warning(
    premium_wallet: str,
    fetch,
    caplog,
) -> None:
    fetch.side_effect = SoftTimeLimitExceeded()
    p = _pipeline(premium_wallet)
    with (
        mock.patch.object(services, "_note_poll") as in_poll,
        mock.patch.object(tasks, "_note_poll") as in_task,
        caplog.at_level(logging.WARNING),
    ):
        assert poll_feed_pipeline(p.id) == 0
    in_poll.assert_not_called()
    in_task.assert_called_once_with(p, services.FEED_TOO_SLOW_ERROR)
    assert [r.levelno for r in caplog.records] == [logging.WARNING]


@pytest.mark.django_db
def test_check_now_logs_a_failed_poll(premium_wallet: str, fetch, caplog) -> None:
    """It swallows the exception, so poll_pipeline's log is the only one."""
    fetch.side_effect = httpx.ConnectError("refused")
    p = _pipeline(premium_wallet)
    assert services.check_now(p) == 0
    assert len([r for r in caplog.records if r.levelno >= logging.ERROR]) == 1
    p.refresh_from_db()
    assert p.last_error == "refused"


@pytest.mark.django_db
def test_check_now_still_429_after_scheduled_poll(premium_wallet: str, fetch) -> None:
    p = _pipeline(premium_wallet)
    poll_feed_pipeline(p.id)
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = APIClient().post(
            f"/api/auto-publish/pipelines/{p.id}/check",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "nextCheckAt" in res.json()
    fetch.assert_called_once()


@pytest.fixture
def dispatch():
    with mock.patch(
        "permapress_api.auto_publish.tasks.poll_feed_pipeline.apply_async",
    ) as apply_async:
        yield apply_async


def _dispatched_ids(dispatch) -> list[int]:
    return [c.kwargs["args"][0] for c in dispatch.call_args_list]


@pytest.mark.django_db
def test_beat_dispatches_one_task_per_enabled_feed(
    premium_wallet: str,
    dispatch,
) -> None:
    a = _pipeline(premium_wallet)
    b = _pipeline(premium_wallet)
    _pipeline(premium_wallet, enabled=False)
    assert poll_all_feed_pipelines() == 2  # noqa: PLR2004
    assert sorted(_dispatched_ids(dispatch)) == sorted([a.id, b.id])


@pytest.mark.django_db
def test_beat_spreads_dispatch_over_the_interval(premium_wallet: str, dispatch) -> None:
    call_command("setup_feed_poll_schedule")
    for _ in range(4):
        _pipeline(premium_wallet)
    poll_all_feed_pipelines()
    assert [c.kwargs["countdown"] for c in dispatch.call_args_list] == [
        0,
        135,
        270,
        405,
    ]
    assert all(c.kwargs["expires"] == 600 for c in dispatch.call_args_list)  # noqa: PLR2004


@pytest.mark.django_db
def test_beat_without_schedule_dispatches_at_once(
    premium_wallet: str,
    dispatch,
) -> None:
    _pipeline(premium_wallet)
    _pipeline(premium_wallet)
    poll_all_feed_pipelines()
    assert [c.kwargs["countdown"] for c in dispatch.call_args_list] == [0, 0]
    assert all(c.kwargs["expires"] is None for c in dispatch.call_args_list)


@pytest.mark.django_db
def test_beat_dispatches_least_recently_polled_first(
    premium_wallet: str,
    dispatch,
) -> None:
    now = timezone.now()
    recent = _pipeline(premium_wallet, last_polled_at=now - timedelta(minutes=5))
    old = _pipeline(premium_wallet, last_polled_at=now - timedelta(hours=3))
    never = _pipeline(premium_wallet)
    poll_all_feed_pipelines()
    assert _dispatched_ids(dispatch) == [never.id, old.id, recent.id]


@pytest.mark.django_db
def test_two_cycles_fetch_a_feed_once(premium_wallet: str, dispatch, fetch) -> None:
    p = _pipeline(premium_wallet)
    poll_all_feed_pipelines()
    poll_all_feed_pipelines()
    for pipeline_id in _dispatched_ids(dispatch):
        poll_feed_pipeline(pipeline_id)
    assert _dispatched_ids(dispatch) == [p.id, p.id]
    fetch.assert_called_once()


@pytest.mark.django_db
def test_poll_feed_pipeline_past_due_keeps_last_checked(fetch) -> None:
    """A skipped poll is not a check, so "last checked" stays put (principle 3)."""
    wallet = "0x0000000000000000000000000000000000000002"
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id="cus_poll_past_due",
        stripe_subscription_id="sub_poll_past_due",
        status="past_due",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    earlier = timezone.now() - timedelta(hours=1)
    p = _pipeline(wallet, last_polled_at=earlier)
    assert poll_feed_pipeline(p.id) == 0
    p.refresh_from_db()
    assert p.last_polled_at == earlier
    assert p.last_error == "Premium lapsed; polling skipped"
    fetch.assert_not_called()
