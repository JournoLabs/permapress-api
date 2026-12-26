"""Run test on a Re-publish post, and the Re-publish's own author rule."""

from __future__ import annotations

import copy
from datetime import timedelta
from typing import Any
from unittest import mock

import httpx
import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.services import apply_resolve_mappings
from permapress_api.auto_publish.services import item_author
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.site_migration import trial
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.inspect import held_name
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.auto_publish.tests.fake_site import SlowSidecar
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
BODY = "<p>The whole post, as the site printed it.</p>"


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def api(db) -> APIClient:
    Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )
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


@pytest.fixture
def site(ready_migration):
    fetcher = site_for(ready_migration)
    with mock.patch.object(trial, "Fetcher", return_value=fetcher):
        yield fetcher


def first(m) -> MigrationCandidate:
    return m.candidates.get(canonical_url="https://ghost.test/post-1")


def with_authors(pipeline, entries=(), unassigned="hold"):
    doc = copy.deepcopy(REPUBLISH_MAP)
    doc["mappings"].append(
        {
            "sourceId": "rss-creator",
            "propertyName": "authors",
            "resolve": "lookup",
            "lookup": {"entries": list(entries)},
        },
    )
    pipeline.mapping_document = doc
    pipeline.unassigned_author = unassigned
    pipeline.save()


def test_a_candidate_test_maps_the_extracted_page_and_seals_nothing(
    ready_migration,
    sidecar,
):
    c = first(ready_migration)
    with mock.patch(
        "permapress_api.auto_publish.services.publish_property_bag",
    ) as publish:
        run, bag, missing = trial.test_candidate(
            ready_migration,
            c,
            site_for(ready_migration),
        )
    publish.assert_not_called()
    assert run.status == Status.TESTED
    assert run.migration_id == ready_migration.pk
    assert run.item_key.startswith("__test__:")
    assert run.item_key.endswith("https://ghost.test/post-1")
    assert run.seed_uid == ""
    assert bag is not None
    assert bag["html"] == BODY
    assert bag["title"] == "Post 1"
    assert bag["slug"]
    assert missing == []
    assert run.raw_item["content:encoded"] == BODY
    c.refresh_from_db()
    assert c.extracted_ms is not None


def test_a_link_extract_edge_reuses_the_prefetched_page(ready_migration, sidecar):
    pipeline = ready_migration.pipeline
    doc = copy.deepcopy(REPUBLISH_MAP)
    for edge in doc["mappings"]:
        if edge.get("propertyName") == "html":
            edge["sourceId"] = "rss-link"
            edge["resolve"] = "extract"
    pipeline.mapping_document = doc
    pipeline.save()
    with (
        mock.patch("permapress_api.auto_publish.services.extract_article") as extract,
        mock.patch("permapress_api.auto_publish.services.classify_url") as classify,
    ):
        _run, bag, _ = trial.test_candidate(
            ready_migration,
            first(ready_migration),
            site_for(ready_migration),
        )
    extract.assert_not_called()
    classify.assert_not_called()
    assert bag["html"] == BODY
    assert bag["importUrl"] == "https://ghost.test/post-1/"


def test_the_republish_rule_replaces_the_pipelines_for_its_runs_only(
    ready_migration,
    sidecar,
):
    pipeline = ready_migration.pipeline
    with_authors(pipeline, unassigned="hold")
    ready_migration.unassigned_author = "name_only"
    ready_migration.save()
    c = first(ready_migration)
    assert held_name(c, ready_migration) == ""
    run, bag, _ = trial.test_candidate(ready_migration, c, site_for(ready_migration))
    assert run.held_author == ""
    assert run.error == ""
    assert bag is not None
    doc = pipeline_mapping_document(pipeline)
    raw = {"title": "Feed post", "creator": "Ada Lovelace"}
    assert item_author(pipeline, raw, doc).held
    assert not item_author(pipeline, raw, doc, ready_migration).held
    # A feed item on the same pipeline still holds.
    feed_run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="feed-1",
        raw_item={**raw, "content:encoded": BODY},
    )
    with mock.patch(
        "permapress_api.auto_publish.services.wallet_is_premium",
        return_value=True,
    ):
        map_run(feed_run.pk)
    feed_run.refresh_from_db()
    assert feed_run.status == Status.HELD


def test_without_its_own_rule_a_republish_follows_the_pipeline(ready_migration):
    with_authors(ready_migration.pipeline, unassigned="hold")
    assert held_name(first(ready_migration), ready_migration) == "Ada Lovelace"


def test_a_404_at_test_is_a_tested_run_with_the_sentence(ready_migration, sidecar):
    run, bag, missing = trial.test_candidate(
        ready_migration,
        first(ready_migration),
        FakeFetcher(),
    )
    assert run.status == Status.TESTED
    assert run.error == "The page is gone from ghost.test (404)."
    assert bag is None
    assert missing == []
    assert run.migration_id == ready_migration.pk
    sidecar.assert_not_called()


def test_a_held_author_comes_first_and_the_test_still_counts(
    ready_migration,
    sidecar,
):
    pipeline = ready_migration.pipeline
    with_authors(pipeline, unassigned="hold")
    for edge in pipeline.mapping_document["mappings"]:
        if edge.get("propertyName") == "html":
            edge["sourceId"] = "rss-body"
    pipeline.save()
    fetcher: Any = site_for(ready_migration)
    run, bag, missing = trial.test_candidate(
        ready_migration,
        first(ready_migration),
        fetcher,
    )
    assert run.status == Status.TESTED
    assert run.held_author == "Ada Lovelace"
    assert run.error == "Ada Lovelace isn't on the authors list."
    assert bag is not None
    assert missing == ["html"]
    assert trial.tested_since_map_change(ready_migration)


def test_a_mapping_failure_is_a_sentence_and_the_test_still_counts(
    ready_migration,
    sidecar,
):
    sidecar.side_effect = ValueError("KeyError: 'x'")
    fetcher: Any = site_for(ready_migration)
    run, bag, _ = trial.test_candidate(
        ready_migration,
        first(ready_migration),
        fetcher,
    )
    assert run.status == Status.TESTED
    assert run.error == (
        "PermaPress couldn't shape this post from ghost.test with the map. Try again."
    )
    assert bag is None
    assert trial.tested_since_map_change(ready_migration)


def test_tested_since_map_change_follows_mapping_updated_at(ready_migration, sidecar):
    pipeline = ready_migration.pipeline
    assert not trial.tested_since_map_change(ready_migration)
    trial.test_candidate(ready_migration, first(ready_migration), FakeFetcher())
    # A failed test counts, and with no map change on record any test counts.
    assert trial.tested_since_map_change(ready_migration)
    pipeline.mapping_updated_at = timezone.now() + timedelta(seconds=1)
    pipeline.save()
    assert not trial.tested_since_map_change(ready_migration)
    # A feed's Tested run doesn't count for the Re-publish.
    FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="__test__:x:feed",
        status=Status.TESTED,
        created_at=timezone.now() + timedelta(seconds=5),
    )
    assert not trial.tested_since_map_change(ready_migration)


def test_test_endpoint_answers_run_bag_missing(api, ready_migration, sidecar, site):
    c = first(ready_migration)
    res = api.post(
        f"/api/migrations/{ready_migration.pk}/test",
        {"candidateId": c.pk},
        format="json",
    )
    assert res.status_code == status.HTTP_200_OK, res.content
    body = res.json()
    assert body["run"]["status"] == "Tested"
    assert body["run"]["migrationId"] == ready_migration.pk
    assert body["bag"]["html"] == BODY
    assert body["missing"] == []


def test_test_refuses_an_unreadable_candidate_and_another_migrations(
    api,
    ready_migration,
    other_ready_migration,
    sidecar,
    site,
):
    url = f"/api/migrations/{ready_migration.pk}/test"
    other = other_ready_migration.candidates.first()
    res = api.post(url, {"candidateId": other.pk}, format="json")
    assert res.status_code == status.HTTP_404_NOT_FOUND
    c = first(ready_migration)
    for reason in (Reason.UNREADABLE, Reason.NOT_A_POST):
        c.state = State.EXCLUDED
        c.excluded_reason = reason
        c.save()
        res = api.post(url, {"candidateId": c.pk}, format="json")
        assert res.status_code == status.HTTP_409_CONFLICT
    res = api.post(url, {"candidateId": "x"}, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    second = ready_migration.candidates.exclude(pk=c.pk).first()
    for state in ("verifying", "discovering", "inspecting", "cancelled", "failed"):
        ready_migration.status = state
        ready_migration.save()
        res = api.post(url, {"candidateId": second.pk}, format="json")
        assert res.status_code == status.HTTP_409_CONFLICT, state
    assert not FeedItemRun.objects.filter(status=Status.TESTED).exists()


def test_a_busy_site_is_503(api, ready_migration, sidecar):
    busy = FakeFetcher(fail_on={})
    busy.extract = mock.Mock(side_effect=HostBusyError("ghost.test", 30))
    with mock.patch.object(trial, "Fetcher", return_value=busy):
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": first(ready_migration).pk},
            format="json",
        )
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == "ghost.test asked us to wait. Try again in a minute."


def test_a_refused_address_is_a_test_that_failed(api, ready_migration, sidecar):
    c = first(ready_migration)
    refused = FakeFetcher(fail_on={c.url: FetchRefusedError("URL host is not allowed")})
    with mock.patch.object(trial, "Fetcher", return_value=refused):
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": c.pk},
            format="json",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["run"]["error"] == (
        "Couldn't read this page on ghost.test: URL host is not allowed"
    )
    assert res.json()["bag"] is None


def test_a_transport_error_is_503_and_no_test(api, ready_migration, sidecar):
    c = first(ready_migration)
    down = FakeFetcher(fail_on={c.url: httpx.ConnectError("down")})
    with mock.patch.object(trial, "Fetcher", return_value=down):
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": c.pk},
            format="json",
        )
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == (
        "PermaPress couldn't read ghost.test just now. Try again in a minute."
    )
    assert not trial.tested_since_map_change(ready_migration)


def test_a_site_past_the_time_budget_is_503_and_no_test(api, ready_migration, sidecar):
    slow = FakeFetcher(fail_on={first(ready_migration).url: OverBudgetError("x")})
    with mock.patch.object(trial, "Fetcher", return_value=slow) as fetcher:
        res = api.post(
            f"/api/migrations/{ready_migration.pk}/test",
            {"candidateId": first(ready_migration).pk},
            format="json",
        )
    fetcher.assert_called_once_with(budget_s=REQUEST_BUDGET_S)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == (
        "PermaPress couldn't read ghost.test just now. Try again in a minute."
    )
    assert not FeedItemRun.objects.filter(status=Status.TESTED).exists()


IMAGE = "https://cdn.test/cover.jpg"
OTHER_PAGE = "https://elsewhere.test/story"


def run_slow_test(api, m, slow: SlowSidecar, media_class: str):
    page = {"status": 200, "page": {"html": BODY}}
    services = "permapress_api.auto_publish.services"
    cache.clear()
    cache.set("migration:robots:ghost.test", {"allow": True, "body": ""})
    with (
        mock.patch.object(trial, "Fetcher", slow.fetcher),
        mock.patch.object(
            ingest_client,
            "extract_for_archive",
            slow.read("post", page),
        ),
        mock.patch(
            f"{services}.classify_url",
            slow.read("classify", {"class": media_class}),
        ),
        mock.patch(f"{services}.extract_article", slow.read("extract", {"html": BODY})),
        mock.patch(
            f"{services}.fetch_remote_file",
            slow.read("file", {"base64": "AA==", "contentType": "image/jpeg"}),
        ),
    ):
        return api.post(
            f"/api/migrations/{m.pk}/test",
            {"candidateId": first(m).pk},
            format="json",
        )


@pytest.fixture
def map_reads(ready_migration):
    """A map that reads another page for the body, or a file for the image."""

    def install(job: str) -> str:
        pipeline = ready_migration.pipeline
        url = OTHER_PAGE if job == "extract" else IMAGE
        ready_migration.candidates.update(feature_image_url=url)
        doc = copy.deepcopy(REPUBLISH_MAP)
        target = "html" if job == "extract" else "featureImage"
        doc["mappings"] = [e for e in doc["mappings"] if e["propertyName"] != target]
        doc["mappings"].append(
            {"sourceId": "rss-enclosure", "propertyName": target, "resolve": job},
        )
        pipeline.mapping_document = doc
        pipeline.save()
        return "html" if job == "extract" else "image"

    return install


@pytest.mark.parametrize(
    ("job", "slow_read"),
    [
        ("extract", "classify"),
        ("extract", "extract"),
        ("file", "classify"),
        ("file", "file"),
    ],
)
@pytest.mark.parametrize("held", [False, True])
def test_the_maps_reads_share_the_budget_and_past_it_is_503(  # noqa: PLR0913, PLR0917
    api,
    ready_migration,
    sidecar,
    map_reads,
    job,
    slow_read,
    held,
):
    media_class = map_reads(job)
    if held:
        # An error in the map is a hold for a held author; running out of time isn't.
        doc = ready_migration.pipeline.mapping_document
        doc["mappings"].append(
            {
                "sourceId": "rss-creator",
                "propertyName": "authors",
                "resolve": "lookup",
                "lookup": {"entries": []},
            },
        )
        ready_migration.pipeline.save()
    slow = SlowSidecar(post=10, **{slow_read: 80})
    start = slow.now
    res = run_slow_test(api, ready_migration, slow, media_class)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res.content
    assert res.json()["error"] == (
        "PermaPress couldn't read ghost.test just now. Try again in a minute."
    )
    assert slow.now - start == REQUEST_BUDGET_S
    assert not FeedItemRun.objects.filter(status=Status.TESTED).exists()


@pytest.mark.parametrize("job", ["extract", "file"])
def test_the_maps_reads_get_what_the_post_left(
    api,
    ready_migration,
    sidecar,
    map_reads,
    job,
):
    slow = SlowSidecar(post=10, classify=5, extract=5, file=5)
    res = run_slow_test(api, ready_migration, slow, map_reads(job))
    assert res.status_code == status.HTTP_200_OK, res.content
    assert res.json()["run"]["error"] in ("", None)
    assert slow.timeouts == {"post": 25, "classify": 15, job: 10}


def test_a_publish_reads_at_the_reads_own_limits(ready_migration, map_reads):
    map_reads("file")
    with (
        mock.patch(
            "permapress_api.auto_publish.services.classify_url",
            return_value={"class": "image"},
        ) as classify,
        mock.patch(
            "permapress_api.auto_publish.services.fetch_remote_file",
            return_value={"base64": "AA==", "contentType": "image/jpeg"},
        ) as fetch,
    ):
        bag = apply_resolve_mappings(
            {},
            {"enclosure": {"url": IMAGE}},
            ready_migration.pipeline.mapping_document,
        )
    assert bag["featureImage"] == "data:image/jpeg;base64,AA=="
    classify.assert_called_once_with(IMAGE)
    fetch.assert_called_once_with(IMAGE)


def test_tests_list_marks_those_before_the_map_changed(
    api,
    ready_migration,
    sidecar,
    site,
):
    c1 = first(ready_migration)
    c2 = ready_migration.candidates.get(canonical_url="https://ghost.test/post-2")
    old, _, _ = trial.test_candidate(ready_migration, c1, site)
    pipeline = ready_migration.pipeline
    pipeline.mapping_updated_at = timezone.now() + timedelta(seconds=1)
    pipeline.save()
    new, _, _ = trial.test_candidate(ready_migration, c2, site)
    FeedItemRun.objects.filter(pk=new.pk).update(
        created_at=timezone.now() + timedelta(seconds=2),
    )
    res = api.get(f"/api/migrations/{ready_migration.pk}/tests")
    assert res.status_code == status.HTTP_200_OK
    tests = res.json()["tests"]
    assert [(t["run"]["id"], t["candidateId"], t["sinceMapChange"]) for t in tests] == [
        (new.pk, c2.pk, True),
        (old.pk, c1.pk, False),
    ]


def test_feed_run_test_is_unchanged(api, ready_migration, sidecar):
    pipeline = ready_migration.pipeline
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[
                {"guid": "g1", "title": "Feed post", "content:encoded": BODY},
            ],
        ),
    ):
        res = api.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/test",
            {"itemIndex": 0},
            format="json",
        )
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["skipped"] is False
    assert body["missing"] == []
    assert body["bag"]["html"] == BODY
    assert body["run"]["migrationId"] is None
    run = FeedItemRun.objects.get(pk=body["run"]["id"])
    assert run.item_key.startswith("__test__:")
    assert run.item_key.endswith(":g1")
