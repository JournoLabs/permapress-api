"""A Re-publish's side of its pipeline: map edits pause it, feedless pipelines."""

from __future__ import annotations

import copy
import json

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.services import mapping_changed
from permapress_api.auto_publish.services import pipeline_to_dict
from permapress_api.auto_publish.services import run_to_dict
from permapress_api.auto_publish.site_migration.discovery import finish
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

Status = Migration.Status


def client_for(wallet: str) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    return c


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
    return client_for(MIGRATION_WALLET)


def authors_map(entries: list[dict]) -> dict:
    doc = copy.deepcopy(REPUBLISH_MAP)
    doc["mappings"].append(
        {
            "sourceId": "rss-creator",
            "propertyName": "authors",
            "resolve": "lookup",
            "lookup": {"entries": entries},
        },
    )
    return doc


def put_pipeline(api: APIClient, pipeline: FeedPipeline, doc: dict, **kw):
    body = {
        "feedUrl": pipeline.feed_url,
        "mappingDocument": doc,
        "enabled": pipeline.enabled,
        **kw,
    }
    return api.put(
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        body,
        format="json",
    )


def other_html_map() -> dict:
    doc = copy.deepcopy(REPUBLISH_MAP)
    for edge in doc["mappings"]:
        if edge.get("propertyName") == "html":
            edge["sourceId"] = "rss-description"
    return doc


def test_saving_a_changed_map_stamps_and_pauses_running_republishes(
    api,
    ready_migration,
):
    ready_migration.status = Status.RUNNING
    ready_migration.save()
    pipeline = ready_migration.pipeline
    res = put_pipeline(api, pipeline, other_html_map())
    assert res.status_code == status.HTTP_200_OK, res.content
    ready_migration.refresh_from_db()
    pipeline.refresh_from_db()
    assert ready_migration.status == Status.PAUSED
    assert ready_migration.paused_reason == "map_changed"
    assert ready_migration.paused_at is not None
    assert pipeline.mapping_updated_at is not None
    assert res.json()["republish"] == {
        "id": ready_migration.pk,
        "status": "paused",
        "pausedReason": "map_changed",
    }


def test_saving_the_same_map_pauses_nothing(api, ready_migration):
    ready_migration.status = Status.RUNNING
    ready_migration.save()
    pipeline = ready_migration.pipeline
    res = put_pipeline(api, pipeline, copy.deepcopy(REPUBLISH_MAP))
    assert res.status_code == status.HTTP_200_OK
    ready_migration.refresh_from_db()
    pipeline.refresh_from_db()
    assert ready_migration.status == Status.RUNNING
    assert pipeline.mapping_updated_at is None


def test_writing_author_entries_is_not_a_map_edit(api, ready_migration):
    pipeline = ready_migration.pipeline
    pipeline.mapping_document = authors_map([])
    pipeline.save()
    ready_migration.status = Status.RUNNING
    ready_migration.save()
    res = api.put(
        f"/api/auto-publish/pipelines/{pipeline.pk}/authors",
        {"entries": [{"value": "Ada Lovelace", "ref": "0xada"}]},
        format="json",
    )
    assert res.status_code == status.HTTP_200_OK, res.content
    # A full save carrying the new entries is not a map edit either.
    doc = authors_map([{"value": "Ada Lovelace", "refs": ["0xada", "0xbyron"]}])
    res = put_pipeline(api, pipeline, doc)
    assert res.status_code == status.HTTP_200_OK
    ready_migration.refresh_from_db()
    pipeline.refresh_from_db()
    assert ready_migration.status == Status.RUNNING
    assert pipeline.mapping_updated_at is None


def test_mapping_changed_ignores_entries_only():
    a = authors_map([{"value": "Ada", "ref": "0x1"}])
    b = authors_map([])
    assert not mapping_changed(a, b)
    assert mapping_changed(b, other_html_map())
    assert not mapping_changed(REPUBLISH_MAP, json.loads(json.dumps(REPUBLISH_MAP)))


def test_a_paused_or_done_republish_is_not_touched_by_a_map_edit(
    api,
    ready_migration,
):
    ready_migration.status = Status.PAUSED
    ready_migration.paused_reason = "author"
    ready_migration.save()
    done = Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        pipeline=ready_migration.pipeline,
        source_url="https://ghost.test/old/",
        scope="https://ghost.test/old/",
        status=Status.DONE,
    )
    res = put_pipeline(api, ready_migration.pipeline, other_html_map())
    assert res.status_code == status.HTTP_200_OK
    ready_migration.refresh_from_db()
    done.refresh_from_db()
    assert ready_migration.paused_reason == "author"
    assert done.status == Status.DONE
    assert done.paused_reason == ""


def test_a_feedless_pipeline_can_be_saved_off_but_not_turned_on(api):
    res = api.post(
        "/api/auto-publish/pipelines",
        {
            "publicationSeedUid": MIGRATION_PUBLICATION,
            "feedUrl": "",
            "mappingDocument": REPUBLISH_MAP,
            "enabled": False,
        },
        format="json",
    )
    assert res.status_code == status.HTTP_201_CREATED, res.content
    body = res.json()
    assert body["feedUrl"] is None
    pipeline = FeedPipeline.objects.get(pk=body["id"])
    assert pipeline.feed_url == ""
    assert pipeline.mapping_updated_at is not None
    res = put_pipeline(api, pipeline, REPUBLISH_MAP, enabled=True)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error"] == "Add a feed address to turn Auto-publish on."
    pipeline.refresh_from_db()
    assert pipeline.enabled is False
    # A missing feedUrl is still refused, so a PUT can't blank a stored feed.
    res = api.put(
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        {"mappingDocument": REPUBLISH_MAP, "enabled": False},
        format="json",
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error"] == "Missing feedUrl"


def test_discovery_without_a_feed_makes_a_feedless_pipeline(migration):
    migration.status = Status.DISCOVERING
    migration.save()
    assert finish(migration)
    migration.refresh_from_db()
    pipeline = migration.pipeline
    assert pipeline is not None
    assert pipeline.feed_url == ""
    assert pipeline.enabled is False
    assert pipeline.wallet_address == migration.wallet_address
    assert pipeline.publication_seed_uid == migration.publication_seed_uid
    assert pipeline.chain_id == migration.chain_id
    assert migration.status == Status.INSPECTING


def test_discovery_with_a_pipeline_makes_no_other(ready_migration):
    ready_migration.status = Status.DISCOVERING
    ready_migration.save()
    before = FeedPipeline.objects.count()
    assert finish(ready_migration)
    assert FeedPipeline.objects.count() == before


def test_pipeline_dict_names_its_republish(ready_migration):
    pipeline = ready_migration.pipeline
    assert pipeline_to_dict(pipeline)["republish"] == {
        "id": ready_migration.pk,
        "status": "ready",
        "pausedReason": None,
    }
    ready_migration.status = Status.CANCELLED
    ready_migration.save()
    assert pipeline_to_dict(pipeline)["republish"] is None
    pipeline.feed_url = ""
    assert pipeline_to_dict(pipeline)["feedUrl"] is None


def test_run_dict_names_its_migration(ready_migration):
    pipeline = ready_migration.pipeline
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k",
        migration=ready_migration,
    )
    feed = FeedItemRun.objects.create(pipeline=pipeline, item_key="f")
    assert run_to_dict(run)["migrationId"] == ready_migration.pk
    assert run_to_dict(feed)["migrationId"] is None


def test_migrations_list_filters_by_pipeline_and_wallet(
    api,
    ready_migration,
    other_ready_migration,
):
    second = Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        source_url="https://blog.test/",
        scope="https://blog.test/",
    )
    res = api.get("/api/migrations")
    assert res.status_code == status.HTTP_200_OK
    assert [m["id"] for m in res.json()["migrations"]] == [
        second.pk,
        ready_migration.pk,
    ]
    res = api.get(f"/api/migrations?pipelineId={ready_migration.pipeline_id}")
    assert [m["id"] for m in res.json()["migrations"]] == [ready_migration.pk]
    res = api.get(
        f"/api/migrations?pipelineId={other_ready_migration.pipeline_id}",
    )
    assert res.json()["migrations"] == []
    res = api.get("/api/migrations?pipelineId=x")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert other_ready_migration.wallet_address == OTHER_MIGRATION_WALLET
