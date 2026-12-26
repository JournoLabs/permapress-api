"""What the Re-publish tab reads: a sample post, a test's raw item, and the citation."""

from __future__ import annotations

import copy
from unittest import mock

import httpx
import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.services import compose_property_bag
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.site_migration import runs
from permapress_api.auto_publish.site_migration import trial
from permapress_api.auto_publish.site_migration import views
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
BODY = "<p>The whole post, as the site printed it.</p>"
QUEUE = "permapress_api.auto_publish.tasks.publish_feed_item.delay"


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture
def premium(db):
    return Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )


@pytest.fixture
def api(premium) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(MIGRATION_WALLET)}")
    return c


def site_for(m, html: str = BODY) -> FakeFetcher:
    return FakeFetcher(
        pages={
            c.url: Page(page={"html": html, "finalUrl": c.url})
            for c in m.candidates.all()
        },
    )


def first(m) -> MigrationCandidate:
    return m.candidates.get(canonical_url="https://ghost.test/post-1")


def test_test_answers_the_raw_item(api, ready_migration, sidecar):
    with mock.patch.object(trial, "Fetcher", return_value=site_for(ready_migration)):
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": first(ready_migration).pk},
            format="json",
        )
    assert res.status_code == status.HTTP_200_OK, res.content
    raw = res.json()["rawItem"]
    assert raw["content:encoded"] == BODY
    assert raw["link"] == "https://ghost.test/post-1/"


def test_sample_reads_the_nth_inspected_post_newest_first(api, ready_migration):
    fetcher = site_for(ready_migration)
    url = f"/api/migrations/{ready_migration.pk}/sample"
    with mock.patch.object(views, "Fetcher", return_value=fetcher):
        res = api.get(url)
        assert res.status_code == status.HTTP_200_OK, res.content
        body = res.json()
        newest = ready_migration.candidates.get(
            canonical_url="https://ghost.test/post-5",
        )
        assert body["candidateId"] == newest.pk
        assert body["index"] == 0
        assert body["count"] == 6  # noqa: PLR2004
        assert body["rawItem"]["content:encoded"] == BODY
        assert body["rawItem"]["title"] == "Post 5"

        # Undated last, and an index past the end is clamped to it.
        res = api.get(url, {"index": 99})
        assert res.json()["index"] == 5  # noqa: PLR2004
        assert res.json()["rawItem"]["title"] == "Undated"

        # Cached per candidate: a second read doesn't fetch again.
        before = len(fetcher.extracts)
        api.get(url)
        assert len(fetcher.extracts) == before

    assert api.get(url, {"index": "x"}).status_code == status.HTTP_400_BAD_REQUEST


def test_sample_keeps_approved_and_queued_posts(api, ready_migration):
    # Approving posts doesn't take them out of Setup's samples, and the order holds.
    newest = ready_migration.candidates.get(canonical_url="https://ghost.test/post-5")
    MigrationCandidate.objects.filter(pk=newest.pk).update(state=State.QUEUED)
    ready_migration.candidates.filter(state=State.INSPECTED).exclude(
        pk=newest.pk,
    ).update(state=State.APPROVED)
    url = f"/api/migrations/{ready_migration.pk}/sample"
    with mock.patch.object(views, "Fetcher", return_value=site_for(ready_migration)):
        res = api.get(url)
    assert res.status_code == status.HTTP_200_OK, res.content
    assert res.json()["candidateId"] == newest.pk
    assert res.json()["count"] == 6  # noqa: PLR2004


def test_sample_before_inspect_ends_is_409(api, migration):
    for state in ("verifying", "discovering", "inspecting"):
        Migration.objects.filter(pk=migration.pk).update(status=state)
        res = api.get(f"/api/migrations/{migration.pk}/sample")
        assert res.status_code == status.HTTP_409_CONFLICT, state


def test_sample_busy_host_is_503(api, ready_migration):
    busy = FakeFetcher()
    busy.extract = mock.Mock(side_effect=HostBusyError("ghost.test", 30))
    with mock.patch.object(views, "Fetcher", return_value=busy):
        res = api.get(f"/api/migrations/{ready_migration.pk}/sample")
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == "ghost.test asked us to wait. Try again in a minute."


def test_sample_of_a_refused_address_has_no_body(api, ready_migration):
    newest = ready_migration.candidates.get(canonical_url="https://ghost.test/post-5")
    refused = FakeFetcher(
        fail_on={newest.url: FetchRefusedError("URL host is not allowed")},
    )
    with mock.patch.object(views, "Fetcher", return_value=refused):
        res = api.get(f"/api/migrations/{ready_migration.pk}/sample")
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["rawItem"]["title"] == "Post 5"
    assert "content:encoded" not in res.json()["rawItem"]


def test_sample_transport_error_is_503_and_not_cached(api, ready_migration):
    newest = ready_migration.candidates.get(canonical_url="https://ghost.test/post-5")
    down = FakeFetcher(fail_on={newest.url: httpx.ConnectError("down")})
    url = f"/api/migrations/{ready_migration.pk}/sample"
    with mock.patch.object(views, "Fetcher", return_value=down):
        res = api.get(url)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == (
        "PermaPress couldn't read ghost.test just now. Try again in a minute."
    )
    with mock.patch.object(views, "Fetcher", return_value=site_for(ready_migration)):
        assert api.get(url).json()["rawItem"]["content:encoded"] == BODY


def test_sample_past_the_time_budget_is_503_and_not_cached(api, ready_migration):
    newest = ready_migration.candidates.get(canonical_url="https://ghost.test/post-5")
    slow = FakeFetcher(fail_on={newest.url: OverBudgetError(newest.url)})
    url = f"/api/migrations/{ready_migration.pk}/sample"
    with mock.patch.object(views, "Fetcher", return_value=slow) as fetcher:
        res = api.get(url)
    fetcher.assert_called_once_with(budget_s=REQUEST_BUDGET_S)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == (
        "PermaPress couldn't read ghost.test just now. Try again in a minute."
    )
    with mock.patch.object(views, "Fetcher", return_value=site_for(ready_migration)):
        assert api.get(url).json()["rawItem"]["content:encoded"] == BODY


def running(m) -> Migration:
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.RUNNING)
    m.refresh_from_db()
    return m


def run_for(m, slug="post-1") -> FeedItemRun:
    c = m.candidates.get(canonical_url=f"https://ghost.test/{slug}")
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=c.canonical_url,
        item_title=c.title,
        status=Status.DETECTED,
    )
    c.run = run
    c.state = State.QUEUED
    c.save()
    return run


def mapped(run, fetcher) -> FeedItemRun:
    with (
        mock.patch.object(runs, "Fetcher", return_value=fetcher),
        mock.patch(QUEUE),
    ):
        map_run(run.pk)
    run.refresh_from_db()
    return run


def test_a_republish_run_cites_its_page_when_the_map_doesnt(
    ready_migration,
    premium,
    grant,
    sidecar,
):
    m = running(ready_migration)
    run = mapped(run_for(m), site_for(m))
    assert run.status == Status.AWAITING_SIGNER, run.error
    assert run.property_bag["importUrl"] == "https://ghost.test/post-1/"


def test_a_map_that_sets_import_url_keeps_it(ready_migration, premium, grant, sidecar):
    m = running(ready_migration)
    doc = copy.deepcopy(REPUBLISH_MAP)
    doc["mappings"].append({"sourceId": "rss-guid", "propertyName": "importUrl"})
    m.pipeline.mapping_document = doc
    m.pipeline.save()
    run = mapped(run_for(m), site_for(m))
    assert run.property_bag["importUrl"] == "https://ghost.test/post-1"


def test_a_feed_run_gets_no_import_url_added(ready_migration, sidecar):
    pipeline: FeedPipeline = ready_migration.pipeline
    bag = compose_property_bag(
        pipeline,
        {"guid": "g1", "link": "https://ghost.test/feed-post/", "title": "T"},
    )
    assert "importUrl" not in bag


def test_an_unexpected_error_shows_a_sentence_not_the_exception(
    ready_migration,
    premium,
    grant,
    sidecar,
):
    m = running(ready_migration)
    run = run_for(m)
    with mock.patch.object(runs, "read_page", side_effect=RuntimeError("boom at 0x1f")):
        map_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.error == "PermaPress couldn't read this post from ghost.test. Try again."


def test_a_mapping_crash_on_a_republish_run_is_a_sentence(
    ready_migration,
    premium,
    grant,
):
    m = running(ready_migration)
    run = run_for(m)
    with mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        side_effect=RuntimeError("Traceback: KeyError 'x'"),
    ):
        mapped(run, site_for(m))
    assert run.status == Status.FAILED
    assert "Traceback" not in run.error
    assert run.error == (
        "PermaPress couldn't shape this post from ghost.test with the map. Try again."
    )


def test_a_publish_crash_on_a_republish_run_is_a_sentence(
    ready_migration,
    premium,
    grant,
):
    m = running(ready_migration)
    run = run_for(m)
    FeedItemRun.objects.filter(pk=run.pk).update(
        status=Status.AWAITING_SIGNER,
        property_bag={"title": "Post 1"},
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.session_key_for_publish",
            side_effect=RuntimeError("rpc 0xdeadbeef"),
        ),
    ):
        publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.error == "PermaPress couldn't publish this post. Try again."


def test_a_test_runs_crash_is_a_sentence(api, ready_migration):
    with (
        mock.patch.object(trial, "Fetcher", return_value=site_for(ready_migration)),
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            side_effect=RuntimeError("boom at 0x1f"),
        ),
    ):
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": first(ready_migration).pk},
            format="json",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["run"]["error"] == (
        "PermaPress couldn't shape this post from ghost.test with the map. Try again."
    )
