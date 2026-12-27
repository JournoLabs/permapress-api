"""A Re-publish's run through map, Try again and seal."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING
from typing import cast
from unittest import mock

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.publish_client import _landed
from permapress_api.auto_publish.services import RetryRefusedError
from permapress_api.auto_publish.services import SupportRepublishRefusedError
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.services import release_held_author
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.site_migration import runs
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.trial import test_candidate as run_test
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.users.tests.factories import UserFactory

if TYPE_CHECKING:
    from permapress_api.auto_publish.site_migration.fetching import Fetcher

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
BODY = "<p>The whole post, as the site printed it.</p>"
SEED_UID = "0x" + "11" * 32
QUEUE = "permapress_api.auto_publish.tasks.publish_feed_item.delay"
REMAP = "permapress_api.auto_publish.tasks.map_feed_item"
PUBLISH = "permapress_api.auto_publish.services.publish_property_bag"
POST_1 = "https://ghost.test/post-1/"


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture
def session_key():
    with mock.patch(
        "permapress_api.auto_publish.services.session_key_for_publish",
        return_value={"sessionKeyPrivateKey": "0x" + "01" * 32},
    ):
        yield


@pytest.fixture
def premium(db):
    return Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )


@pytest.fixture
def m(ready_migration, premium, grant, sidecar):
    Migration.objects.filter(pk=ready_migration.pk).update(
        status=Migration.Status.RUNNING,
    )
    ready_migration.refresh_from_db()
    return ready_migration


def page(url: str = POST_1, html: str = BODY) -> Page:
    return Page(page={"html": html, "finalUrl": url})


def site(**pages: Page) -> FakeFetcher:
    return FakeFetcher(pages={POST_1: page(), **pages})


def run_for(m, slug="post-1", **fields) -> FeedItemRun:
    c = m.candidates.get(canonical_url=f"https://ghost.test/{slug}")
    fields.setdefault("status", Status.DETECTED)
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=c.canonical_url,
        item_title=c.title,
        **fields,
    )
    c.run = run
    c.state = State.QUEUED
    c.save()
    return run


def mapped(run, fetcher):
    with (
        mock.patch.object(runs, "Fetcher", return_value=fetcher),
        mock.patch(QUEUE) as queue,
    ):
        map_run(run.pk)
    run.refresh_from_db()
    return queue


def test_a_republish_run_maps_the_extracted_page_and_queues_the_publish(m):
    run = run_for(m)
    fetcher = site()
    queue = mapped(run, fetcher)
    assert run.status == Status.AWAITING_SIGNER, run.error
    queue.assert_called_once_with(run.pk)
    assert run.raw_item["content:encoded"] == BODY
    assert run.raw_item["link"] == POST_1
    assert run.property_bag["html"] == BODY
    assert run.property_bag["title"] == "Post 1"
    assert fetcher.extracts == [POST_1]


def test_a_404_at_its_turn_fails_with_the_sentence_and_retry_reads_again(m):
    run = run_for(m)
    gone = site(**{POST_1: Page(status=404)})
    queue = mapped(run, gone)
    assert run.status == Status.FAILED
    assert run.error == "The page is gone from ghost.test (404)."
    queue.assert_not_called()

    with mock.patch(f"{REMAP}.delay") as remap:
        retry_run(run)
    remap.assert_called_once_with(run.pk)
    back = site()
    mapped(run, back)
    assert back.extracts == [POST_1]
    assert run.status == Status.AWAITING_SIGNER


def test_a_404_reads_a_duplicates_url_next(m):
    run = run_for(m)
    c = run.migration_candidate
    MigrationCandidate.objects.create(
        migration=m,
        url="https://ghost.test/p/1",
        canonical_url="https://ghost.test/p/1",
        discovered_by=MigrationCandidate.Source.SITEMAP,
        state=State.EXCLUDED,
        excluded_reason=MigrationCandidate.Reason.DUPLICATE,
        duplicate_of_candidate=c,
    )
    fetcher = site(
        **{
            POST_1: Page(status=404),
            "https://ghost.test/p/1": page("https://ghost.test/p/1"),
        },
    )
    mapped(run, fetcher)
    assert fetcher.extracts == [POST_1, "https://ghost.test/p/1"]
    assert run.status == Status.AWAITING_SIGNER


def test_a_busy_host_requeues_three_times_then_fails(m):
    run = run_for(m)
    busy = FakeFetcher(fail_on={POST_1: HostBusyError("ghost.test", 12.2)})
    for _ in range(3):
        with (
            mock.patch.object(runs, "Fetcher", return_value=busy),
            mock.patch(f"{REMAP}.apply_async") as again,
        ):
            map_run(run.pk)
        again.assert_called_once_with((run.pk,), countdown=13)
        run.refresh_from_db()
        assert run.status == Status.DETECTED
    with (
        mock.patch.object(runs, "Fetcher", return_value=busy),
        mock.patch(f"{REMAP}.apply_async") as again,
    ):
        map_run(run.pk)
    again.assert_not_called()
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.error == "ghost.test kept asking us to wait."


def test_a_run_waiting_on_a_busy_host_is_dated_when_it_is_due(m):
    run = run_for(m)
    busy = FakeFetcher(fail_on={POST_1: HostBusyError("ghost.test", 200)})
    before = timezone.now()
    with (
        mock.patch.object(runs, "Fetcher", return_value=busy),
        mock.patch(f"{REMAP}.apply_async"),
    ):
        map_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    assert run.queued_at >= before + timedelta(seconds=200)
    mapped(run, site())
    assert run.status == Status.AWAITING_SIGNER


def test_a_run_settled_while_its_host_was_busy_is_not_queued(m):
    run = run_for(m)

    def settled(*_a, **_k):
        FeedItemRun.objects.filter(pk=run.pk).update(status=Status.FAILED, error="x")
        host = "ghost.test"
        raise HostBusyError(host, 5)

    with (
        mock.patch.object(runs, "read_page", side_effect=settled),
        mock.patch(f"{REMAP}.apply_async") as again,
    ):
        map_run(run.pk)
    again.assert_not_called()
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.FAILED, "x")


def test_a_cancelled_republishs_run_is_skipped(m):
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.CANCELLED)
    run = run_for(m)
    fetcher = site()
    mapped(run, fetcher)
    assert run.status == Status.SKIPPED
    assert run.error == "The Re-publish was cancelled."
    assert fetcher.extracts == []


def test_a_paused_republishs_run_still_maps(m):
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.PAUSED)
    run = run_for(m)
    mapped(run, site())
    assert run.status == Status.AWAITING_SIGNER


def test_a_republish_run_ignores_when_and_pipeline_off(m):
    m.pipeline.enabled = False
    m.pipeline.publish_when = {
        "join": "all",
        "conditions": [{"field": "rss-title", "op": "is", "value": "Nothing"}],
    }
    m.pipeline.save()
    run = run_for(m, status=Status.FAILED, error="earlier")
    with mock.patch(f"{REMAP}.delay"):
        retry_run(run)
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    mapped(run, site())
    assert run.status == Status.AWAITING_SIGNER


@pytest.mark.parametrize(
    ("state", "sentence"),
    [
        (Migration.Status.PAUSED, "Resume the Re-publish to try this post again."),
        (Migration.Status.CANCELLED, "This Re-publish was cancelled."),
    ],
)
def test_retry_is_refused_while_paused_or_cancelled(m, state, sentence):
    run = run_for(m, status=Status.FAILED)
    Migration.objects.filter(pk=m.pk).update(status=state)
    run.refresh_from_db()
    with pytest.raises(RetryRefusedError, match=sentence):
        retry_run(run)


def held_for(m, slug, name="Grace Hopper"):
    return run_for(m, slug, status=Status.HELD, held_author=name)


def test_release_frees_republish_runs_with_the_pipeline_off(m):
    m.pipeline.enabled = False
    m.pipeline.save()
    run = held_for(m, "post-2")
    with mock.patch(f"{REMAP}.delay") as remap:
        released = release_held_author(m.pipeline, "grace hopper")
    assert [r.pk for r in released] == [run.pk]
    remap.assert_called_once_with(run.pk)


def test_release_skips_a_paused_republishs_runs(m):
    m.pipeline.enabled = False
    m.pipeline.save()
    held_for(m, "post-2")
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.PAUSED)
    with pytest.raises(RetryRefusedError):
        release_held_author(m.pipeline, "Grace Hopper")


def test_release_with_nothing_held_and_the_pipeline_off_is_still_refused(m):
    m.pipeline.enabled = False
    m.pipeline.save()
    with pytest.raises(RetryRefusedError):
        release_held_author(m.pipeline, "Nobody")


def test_release_for_support_leaves_republish_runs(m):
    m.pipeline.enabled = True
    m.pipeline.save()
    run = held_for(m, "post-2")
    with (
        mock.patch(f"{REMAP}.delay"),
        pytest.raises(SupportRepublishRefusedError),
    ):
        release_held_author(
            m.pipeline,
            "Grace Hopper",
            include_migration_runs=False,
        )
    run.refresh_from_db()
    assert run.status == Status.HELD


@pytest.fixture
def support_api(m) -> APIClient:
    SupportAccess.objects.create(
        wallet_address=MIGRATION_WALLET,
        enabled=True,
        can_create=True,
        can_turn_on=True,
    )
    staff = UserFactory.create(is_staff=True)
    c = APIClient()
    token = sign_support_token(staff_user_id=staff.pk, wallet=MIGRATION_WALLET)
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return c


def test_support_cannot_retry_or_release_a_republish_run(m, support_api):
    run = run_for(m, status=Status.FAILED)
    res = support_api.post(
        f"/api/auto-publish/pipelines/{m.pipeline_id}/runs/{run.pk}/retry",
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.data == {
        "error": "Support can't try a Re-publish post again.",
        "code": "support_republish",
    }
    held = held_for(m, "post-2")
    m.pipeline.enabled = True
    m.pipeline.save()
    with mock.patch(f"{REMAP}.delay") as remap:
        res = support_api.post(
            f"/api/auto-publish/pipelines/{m.pipeline_id}/release",
            {"heldAuthor": "Grace Hopper"},
            format="json",
        )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.data["code"] == "support_republish"
    remap.assert_not_called()
    held.refresh_from_db()
    assert held.status == Status.HELD


def test_the_owner_can_retry_a_republish_run(m):
    run = run_for(m, status=Status.FAILED)
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(MIGRATION_WALLET)}")
    with mock.patch(f"{REMAP}.delay"):
        res = c.post(f"/api/auto-publish/pipelines/{m.pipeline_id}/runs/{run.pk}/retry")
    assert res.status_code == status.HTTP_200_OK


def test_a_seal_stamps_the_candidate_and_the_republish(m, session_key):
    run = run_for(
        m,
        status=Status.AWAITING_SIGNER,
        property_bag={"title": "Post 1", "slug": "post-1", "html": BODY},
    )
    with mock.patch(
        PUBLISH,
        return_value={"outcome": "sealed", "seedUid": SEED_UID, "bytesSent": 321},
    ):
        publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.SEALED
    c = run.migration_candidate
    c.refresh_from_db()
    assert c.sealed_at is not None
    assert c.bytes_uploaded == 321  # noqa: PLR2004
    m.refresh_from_db()
    assert m.last_published_at is not None


def test_a_feed_runs_seal_is_unchanged(m, session_key):
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        item_key="feed-1",
        status=Status.AWAITING_SIGNER,
        property_bag={"title": "T", "slug": "t", "html": "<p>T</p>"},
    )
    with mock.patch(PUBLISH, return_value={"outcome": "sealed", "seedUid": SEED_UID}):
        publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.SEALED
    m.refresh_from_db()
    assert m.last_published_at is None


def test_landed_keeps_an_integer_bytes_sent():
    assert _landed({"outcome": "sealed", "seedUid": SEED_UID, "bytesSent": 9}) == {
        "outcome": "sealed",
        "seedUid": SEED_UID,
        "bytesSent": 9,
    }
    assert "bytesSent" not in _landed(
        {"outcome": "sealed", "seedUid": SEED_UID, "bytesSent": "9"},
    )
    assert "bytesSent" not in _landed(
        {"outcome": "sealed", "seedUid": SEED_UID, "bytesSent": True},
    )


def test_a_premium_lapse_mid_run_fails_it_so_try_again_publishes_it(m, premium):
    """Final review I1: a Re-publish post the author signed for isn't dropped."""
    run = run_for(m, status=Status.AWAITING_SIGNER, property_bag={"title": "Post 1"})
    premium.status = "canceled"
    premium.save()
    publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    premium.status = "active"
    premium.save()
    with mock.patch(f"{REMAP}.delay") as remap:
        retry_run(run)
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    remap.assert_called_once_with(run.pk)


def test_a_premium_lapse_at_mapping_fails_a_republish_run(m, premium):
    run = run_for(m)
    premium.status = "canceled"
    premium.save()
    mapped(run, site())
    assert run.status == Status.FAILED


# --- a Re-publish's posts go to the publication it was signed for (0320) -------------


def mapped_publication(run) -> str:
    assert run.property_bag is not None
    return run.property_bag["publication"]


def end_and_change_publication(m, state=Migration.Status.DONE):
    """The Re-publish ends, then the owner gives the feed another publication."""
    Migration.objects.filter(pk=m.pk).update(status=state)
    FeedPipeline.objects.filter(pk=m.pipeline_id).update(
        publication_seed_uid=OTHER_MIGRATION_PUBLICATION,
    )
    m.refresh_from_db()


@pytest.mark.parametrize("state", [Status.HELD, Status.FAILED])
def test_try_again_after_the_feed_changed_keeps_the_signed_publication(m, state):
    run = run_for(m, status=state)
    end_and_change_publication(m)
    run.refresh_from_db()
    with mock.patch(f"{REMAP}.delay"):
        retry_run(run)
    mapped(run, site())
    assert run.status == Status.AWAITING_SIGNER, run.error
    assert mapped_publication(run) == MIGRATION_PUBLICATION


def test_release_after_the_feed_changed_keeps_the_signed_publication(m):
    run = run_for(m, status=Status.HELD, held_author="Grace Hopper")
    end_and_change_publication(m)
    with mock.patch(f"{REMAP}.delay"):
        assert release_held_author(m.pipeline, "Grace Hopper") == [run]
    mapped(run, site())
    assert mapped_publication(run) == MIGRATION_PUBLICATION


def test_a_detected_run_of_a_cancelled_republish_publishes_nowhere(m):
    run = run_for(m)
    end_and_change_publication(m, Migration.Status.CANCELLED)
    queue = mapped(run, site())
    assert run.status == Status.SKIPPED
    assert run.property_bag is None
    queue.assert_not_called()


def test_a_cancel_and_change_while_the_page_is_read_keep_the_signed_publication(m):
    run = run_for(m)
    fetcher = site()
    read = fetcher.extract

    def cancelled_meanwhile(*args, **kwargs):
        end_and_change_publication(m, Migration.Status.CANCELLED)
        return read(*args, **kwargs)

    with mock.patch.object(fetcher, "extract", side_effect=cancelled_meanwhile):
        mapped(run, fetcher)
    assert run.status == Status.AWAITING_SIGNER, run.error
    assert mapped_publication(run) == MIGRATION_PUBLICATION


def test_a_run_test_shows_the_signed_publication(m):
    end_and_change_publication(m)
    post = m.candidates.get(canonical_url="https://ghost.test/post-1")
    _run, bag, _missing = run_test(m, post, cast("Fetcher", site()))
    assert bag is not None
    assert bag["publication"] == MIGRATION_PUBLICATION


def test_a_feed_run_goes_to_the_feeds_current_publication(m):
    end_and_change_publication(m)
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        item_key="feed-1",
        raw_item={
            "title": "T",
            "content:encoded": BODY,
            "link": "https://ghost.test/t/",
        },
    )
    mapped(run, site())
    assert run.status == Status.AWAITING_SIGNER, run.error
    assert mapped_publication(run) == OTHER_MIGRATION_PUBLICATION
