"""0022 sends runs that may have gone out before nonce keys to support."""

from datetime import timedelta
from importlib import import_module

import pytest
from django.apps import apps
from django.utils import timezone

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
OLD = timedelta(hours=2)
FRESH = timedelta(minutes=50)


def flag():
    name = "permapress_api.auto_publish.migrations.0022_flag_runs_sent_without_a_key"
    import_module(name).flag_runs(apps, None)


def make(status, age, *, queued=True, publishing=True, **fields) -> FeedItemRun:
    pipeline = FeedPipeline.objects.create(
        wallet_address="0x00000000000000000000000000000000000000d2",
        publication_seed_uid="pub",
        feed_url="https://example.com/rss",
    )
    at = timezone.now() - age
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        status=status,
        created_at=timezone.now() - max(age, OLD),
        queued_at=at if queued else None,
        publishing_at=at if publishing else None,
        **fields,
    )


@pytest.mark.parametrize(
    "fields",
    [
        {"status": Status.PUBLISHING},
        # Before 0010 awaiting_signer meant publishing, and stamped no time.
        {"status": Status.AWAITING_SIGNER, "queued": False, "publishing": False},
    ],
)
def test_flags_an_old_run_that_may_have_gone_out_without_a_key(fields):
    run = make(age=OLD, property_bag={"title": "T"}, **fields)
    flag()
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.needs_check is True
    assert run.error == (
        "This post may have been published before PermaPress stopped. Support needs "
        "to check it before it can be tried again."
    )
    assert run.property_bag == {"title": "T"}


@pytest.mark.parametrize(
    "fields",
    [
        {"status": Status.PUBLISHING, "age": OLD, "nonce_from_block": 900},
        {"status": Status.PUBLISHING, "age": FRESH},
        {"status": Status.AWAITING_SIGNER, "age": OLD, "publishing": False},
        {"status": Status.FAILED, "age": OLD},
        {"status": Status.DETECTED, "age": OLD},
    ],
)
def test_leaves_the_rest(fields):
    run = make(**fields)
    flag()
    run.refresh_from_db()
    assert run.status == fields["status"]
    assert run.needs_check is False


def test_leaves_a_queued_run_without_a_time_inside_the_hour():
    run = make(Status.AWAITING_SIGNER, FRESH, queued=False, publishing=False)
    FeedItemRun.objects.filter(pk=run.pk).update(created_at=timezone.now() - FRESH)
    flag()
    run.refresh_from_db()
    assert run.status == Status.AWAITING_SIGNER
