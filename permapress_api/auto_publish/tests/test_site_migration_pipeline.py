"""A Re-publish's side of its pipeline: map edits pause it, feedless pipelines."""

from __future__ import annotations

import copy
import json
from unittest import mock

import httpx
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.services import mapping_changed
from permapress_api.auto_publish.services import pipeline_to_dict
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.services import run_to_dict
from permapress_api.auto_publish.site_migration import views as migration_views
from permapress_api.auto_publish.site_migration.discovery import finish
from permapress_api.auto_publish.site_migration.linkback import LinkCheck
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_PUBLICATION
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


@pytest.fixture(autouse=True)
def _the_site_links_back():
    """feed-link-back is on in staging too, so moving a feed that is on checks its link
    (0345). test_feed_link_turn_on.py covers what a miss does."""
    with mock.patch.object(feed_links, "check", return_value=LinkCheck(passed=True)):
        yield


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


# --- the publication can't change under a Re-publish --------------------------------

ENDED = (Status.DONE, Status.CANCELLED, Status.FAILED)
UNFINISHED = [s for s in Status if s not in ENDED]
PUBLICATION_IN_USE = (
    "A Re-publish is using this feed, so the feed's publication can't change. "
    "Cancel the Re-publish or let it finish first."
)
FEED_ITEMS = "permapress_api.auto_publish.views.feed_items"


def stored(pipeline: FeedPipeline) -> dict:
    return dict(FeedPipeline.objects.filter(pk=pipeline.pk).values().get())


@pytest.mark.parametrize("state", UNFINISHED)
def test_an_unfinished_republish_refuses_another_publication(
    api,
    ready_migration,
    state,
):
    ready_migration.status = state
    ready_migration.save()
    pipeline = ready_migration.pipeline
    before = stored(pipeline)
    with mock.patch(FEED_ITEMS, return_value=[{"guid": "new-key"}]):
        res = put_pipeline(
            api,
            pipeline,
            other_html_map(),
            publicationSeedUid=OTHER_MIGRATION_PUBLICATION,
            publicationName="Another",
            feedUrl="https://ghost.test/other/",
            enabled=True,
        )
    assert res.status_code == status.HTTP_409_CONFLICT, res.content
    assert res.json() == {"error": PUBLICATION_IN_USE}
    assert stored(pipeline) == before
    ready_migration.refresh_from_db()
    assert ready_migration.status == state


@pytest.mark.parametrize("state", ENDED)
def test_an_ended_republish_lets_the_publication_change(api, ready_migration, state):
    ready_migration.status = state
    ready_migration.save()
    pipeline = ready_migration.pipeline
    res = put_pipeline(
        api,
        pipeline,
        REPUBLISH_MAP,
        publicationSeedUid=OTHER_MIGRATION_PUBLICATION,
    )
    assert res.status_code == status.HTTP_200_OK, res.content
    pipeline.refresh_from_db()
    assert pipeline.publication_seed_uid == OTHER_MIGRATION_PUBLICATION


@pytest.mark.parametrize(
    "body",
    [{"publicationSeedUid": f" {MIGRATION_PUBLICATION} "}, {}],
    ids=["same", "none"],
)
def test_the_same_publication_or_none_saves_during_a_republish(
    api,
    ready_migration,
    body,
):
    ready_migration.status = Status.RUNNING
    ready_migration.save()
    pipeline = ready_migration.pipeline
    res = put_pipeline(api, pipeline, REPUBLISH_MAP, publicationName="Renamed", **body)
    assert res.status_code == status.HTTP_200_OK, res.content
    pipeline.refresh_from_db()
    assert pipeline.publication_seed_uid == MIGRATION_PUBLICATION
    assert pipeline.publication_name == "Renamed"
    ready_migration.refresh_from_db()
    assert ready_migration.status == Status.RUNNING


def test_a_republish_made_while_the_feed_is_read_refuses_the_change(
    api,
    ready_migration,
):
    pipeline = ready_migration.pipeline
    Migration.objects.filter(pk=ready_migration.pk).update(status=Status.DONE)

    def restart(_url: str) -> list[str]:
        Migration.objects.filter(pk=ready_migration.pk).update(status=Status.RUNNING)
        return []

    before = stored(pipeline)
    with mock.patch(FEED_ITEMS, side_effect=restart):
        res = put_pipeline(
            api,
            pipeline,
            REPUBLISH_MAP,
            publicationSeedUid=OTHER_MIGRATION_PUBLICATION,
            enabled=True,
        )
    assert res.status_code == status.HTTP_409_CONFLICT, res.content
    assert stored(pipeline) == before


def test_a_save_without_a_publication_keeps_one_changed_meanwhile(
    api,
    ready_migration,
):
    pipeline = ready_migration.pipeline

    def change(_url: str) -> list[str]:
        FeedPipeline.objects.filter(pk=pipeline.pk).update(
            publication_seed_uid=OTHER_MIGRATION_PUBLICATION,
        )
        return []

    with mock.patch(FEED_ITEMS, side_effect=change):
        res = put_pipeline(api, pipeline, REPUBLISH_MAP, enabled=True)
    assert res.status_code == status.HTTP_200_OK, res.content
    pipeline.refresh_from_db()
    assert pipeline.publication_seed_uid == OTHER_MIGRATION_PUBLICATION


def test_starting_a_republish_takes_the_lock_a_save_takes(
    api,
    ready_migration,
    row_locks,
):
    """So whichever comes second sees what the first wrote."""
    put_pipeline(api, ready_migration.pipeline, REPUBLISH_MAP)
    assert row_locks == [("FeedPipeline", True)]
    row_locks.clear()
    with mock.patch.object(migration_views, "_publication_refused", return_value=None):
        res = api.post(
            "/api/migrations",
            {
                "publicationSeedUid": MIGRATION_PUBLICATION,
                "sourceUrl": "https://blog.test/",
                "pipelineId": ready_migration.pipeline_id,
            },
            format="json",
        )
    assert res.status_code == status.HTTP_201_CREATED, res.content
    assert row_locks == [("FeedPipeline", True)]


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


@pytest.mark.parametrize(
    ("env", "choice"),
    [("staging", "publish"), ("production", "ask")],
)
def test_a_feedless_pipeline_asks_where_updates_are_dark(
    migration,
    settings,
    env,
    choice,
):
    settings.PERMAPRESS_ENV = env
    migration.status = Status.DISCOVERING
    migration.save()
    assert finish(migration)
    migration.refresh_from_db()
    assert migration.pipeline.on_item_change == choice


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


# --- another feed's Re-publish and a change of publication ---------------------------


SERVICES = "permapress_api.auto_publish.services"
REPUBLISHED = {"guid": "ghost-1", "link": "https://ghost.test/post-1/", "title": "P1"}
ARRIVED = {"guid": "ghost-9", "link": "https://ghost.test/fresh/", "title": "Fresh"}


@pytest.fixture
def second_feed(ready_migration) -> FeedPipeline:
    """Another feed of the site, on, for the publication a finished Re-publish through
    the first feed published post-1 to."""
    post = ready_migration.candidates.get(canonical_url="https://ghost.test/post-1")
    post.run = FeedItemRun.objects.create(
        pipeline=ready_migration.pipeline,
        migration=ready_migration,
        item_key=post.canonical_url,
        status=FeedItemRun.Status.SEALED,
    )
    post.save()
    Migration.objects.filter(pk=ready_migration.pk).update(status=Status.DONE)
    return FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/other.xml",
        mapping_document=copy.deepcopy(REPUBLISH_MAP),
        baseline_item_keys=["old-1"],
        enabled=True,
    )


@pytest.fixture
def feed():
    """The feed's items, for the save and the poll; yields the fetch."""
    with (
        mock.patch(f"{SERVICES}.fetch_feed_xml", return_value="<rss/>") as fetch,
        mock.patch(f"{SERVICES}.parse_feed_xml", return_value=[REPUBLISHED, ARRIVED]),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay"),
    ):
        yield fetch


def move(api, pipeline, publication=OTHER_MIGRATION_PUBLICATION, **kw):
    res = put_pipeline(
        api,
        pipeline,
        copy.deepcopy(REPUBLISH_MAP),
        publicationSeedUid=publication,
        **kw,
    )
    pipeline.refresh_from_db()
    return res


def test_a_post_another_feeds_republish_published_stays_out_after_a_change(
    api,
    second_feed,
    feed,
):
    """Only that post: one that arrived since the last poll goes to the new one."""
    res = move(api, second_feed)
    assert res.status_code == status.HTTP_200_OK, res.content
    assert second_feed.publication_seed_uid == OTHER_MIGRATION_PUBLICATION
    assert second_feed.baseline_item_keys == ["old-1", "ghost-1"]
    assert poll_pipeline(second_feed) == 1
    assert FeedItemRun.objects.get(pipeline=second_feed).item_key == "ghost-9"


def test_a_change_is_refused_when_the_feed_cant_be_read(api, second_feed, feed):
    feed.side_effect = httpx.ConnectError("down")
    res = move(api, second_feed)
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json()["error"] == (
        "Couldn't read the feed: it couldn't be reached. Changing the publication "
        "needs to see which posts a Re-publish already has, so nothing was saved."
    )
    assert second_feed.publication_seed_uid == MIGRATION_PUBLICATION
    assert second_feed.baseline_item_keys == ["old-1"]


def test_a_save_that_keeps_the_publication_reads_nothing(api, second_feed, feed):
    assert move(api, second_feed, MIGRATION_PUBLICATION).status_code == (
        status.HTTP_200_OK
    )
    feed.assert_not_called()


def test_a_feed_that_is_off_reads_nothing(api, second_feed, feed):
    """Turning it on stores every item then (0149)."""
    second_feed.enabled = False
    second_feed.save()
    assert move(api, second_feed).status_code == status.HTTP_200_OK
    feed.assert_not_called()


def test_a_change_with_no_other_feeds_republish_reads_nothing(
    api,
    second_feed,
    feed,
):
    """The poll still finds a Re-publish through the feed itself after the change."""
    Migration.objects.update(pipeline=second_feed)
    assert move(api, second_feed).status_code == status.HTTP_200_OK
    feed.assert_not_called()
    assert poll_pipeline(second_feed) == 1


def test_a_new_feed_url_with_the_change_stores_every_item(api, second_feed, feed):
    res = move(api, second_feed, feedUrl="https://ghost.test/third.xml")
    assert res.status_code == status.HTTP_200_OK
    assert second_feed.baseline_item_keys == ["ghost-1", "ghost-9"]
    feed.assert_called_once()
