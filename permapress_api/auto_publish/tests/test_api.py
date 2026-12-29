"""API tests for premium RSS feed pipelines."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import httpx
import pytest
from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.services import dry_run_pipeline_item
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.billing.models import Subscription

PUB_UID = "pub-seed-uid-test-001"
WALLET = "0x0000000000000000000000000000000000000001"
MAPPING = {
    "version": 1,
    "sourceKind": "rss",
    "mappings": [
        {"sourceId": "rss-title", "propertyName": "title"},
        # Every real map has a slug row; Auto-map adds this derive-only edge (0126).
        {
            "propertyName": "slug",
            "resolve": "derive",
            "derive": {"from": "title", "fallback": True},
        },
        {"sourceId": "rss-content:encoded", "propertyName": "html"},
    ],
}


@pytest.fixture(autouse=True)
def empty_feed_at_turn_on():
    """Turn on reads the feed for its baseline (0149); tests that care override this."""
    with mock.patch(
        "permapress_api.auto_publish.views.feed_items",
        return_value=[],
    ) as keys:
        yield keys


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_feed_test",
        stripe_subscription_id="sub_feed_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


@pytest.mark.django_db
def test_list_pipelines_requires_auth(api_client: APIClient) -> None:
    res = api_client.get("/api/auto-publish/pipelines")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_list_pipelines_empty(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = api_client.get(
            "/api/auto-publish/pipelines",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"pipelines": []}


@pytest.mark.django_db
def test_list_pipelines_own_rows_only(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/mine.xml",
        mapping_document=MAPPING,
        enabled=True,
    )
    FeedPipeline.objects.create(
        publication_seed_uid="other-pub-uid",
        wallet_address="0x0000000000000000000000000000000000000099",
        feed_url="https://example.com/theirs.xml",
        mapping_document=MAPPING,
        enabled=True,
    )
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = api_client.get(
            "/api/auto-publish/pipelines",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert len(body["pipelines"]) == 1
    assert isinstance(body["pipelines"][0]["id"], int)
    assert body["pipelines"][0]["publicationSeedUid"] == PUB_UID
    assert body["pipelines"][0]["feedUrl"] == "https://example.com/mine.xml"


def _jwt(wallet: str):
    return mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=wallet,
    )


def _post_pipeline(
    api_client: APIClient,
    wallet: str,
    **overrides: object,
):
    body = {
        "publicationSeedUid": PUB_UID,
        "feedUrl": "https://example.com/rss.xml",
        "mappingDocument": MAPPING,
        **overrides,
    }
    with _jwt(wallet):
        return api_client.post(
            "/api/auto-publish/pipelines",
            body,
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_put_pipeline_requires_auth(api_client: APIClient) -> None:
    res = api_client.put(
        "/api/auto-publish/pipelines/1",
        {
            "feedUrl": "https://example.com/rss",
            "mappingDocument": MAPPING,
            "enabled": True,
        },
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_put_pipeline_requires_premium(api_client: APIClient) -> None:
    with _jwt(WALLET):
        res = api_client.put(
            "/api/auto-publish/pipelines/1",
            {
                "feedUrl": "https://example.com/rss",
                "mappingDocument": MAPPING,
                "enabled": True,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_post_and_get_pipeline_roundtrip(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    res = _post_pipeline(api_client, premium_wallet, enabled=True)
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()
    pipeline_id = body["id"]
    assert isinstance(pipeline_id, int)
    assert body["publicationSeedUid"] == PUB_UID
    assert body["feedUrl"] == "https://example.com/rss.xml"
    assert body["enabled"] is True
    assert body["mappingDocument"]["mappings"][0]["propertyName"] == "title"

    with _jwt(premium_wallet):
        got = api_client.get(
            f"/api/auto-publish/pipelines/{pipeline_id}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        updated = api_client.put(
            f"/api/auto-publish/pipelines/{pipeline_id}",
            {
                "feedUrl": "https://example.com/other.xml",
                "mappingDocument": MAPPING,
                "enabled": False,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert got.status_code == status.HTTP_200_OK
    assert got.json()["id"] == pipeline_id
    assert got.json()["feedUrl"] == "https://example.com/rss.xml"
    assert updated.status_code == status.HTTP_200_OK
    assert updated.json()["feedUrl"] == "https://example.com/other.xml"
    assert updated.json()["enabled"] is False


@pytest.mark.django_db
@pytest.mark.parametrize("enabled", ["false", "true", 0, 1, None, [], {}])
def test_enabled_must_be_a_boolean(
    api_client: APIClient,
    premium_wallet: str,
    enabled: object,
) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss.xml",
        mapping_document=MAPPING,
        enabled=False,
    )
    created = _post_pipeline(api_client, premium_wallet, enabled=enabled)
    with _jwt(premium_wallet):
        updated = api_client.put(
            f"/api/auto-publish/pipelines/{pipeline.pk}",
            {
                "feedUrl": "https://example.com/rss.xml",
                "mappingDocument": MAPPING,
                "enabled": enabled,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    for res in (created, updated):
        assert res.status_code == status.HTTP_400_BAD_REQUEST
        assert res.json() == {"error": "enabled must be true or false"}
    assert list(FeedPipeline.objects.values_list("pk", "enabled")) == [
        (pipeline.pk, False),
    ]


@pytest.mark.django_db
def test_an_absent_enabled_creates_the_pipeline_off(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    res = _post_pipeline(api_client, premium_wallet)
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["enabled"] is False


@pytest.mark.django_db
def test_put_pipeline_does_not_create(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    with _jwt(premium_wallet):
        res = api_client.put(
            "/api/auto-publish/pipelines/9999",
            {
                "publicationSeedUid": PUB_UID,
                "feedUrl": "https://example.com/rss.xml",
                "mappingDocument": MAPPING,
                "enabled": True,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert FeedPipeline.objects.count() == 0


@pytest.mark.django_db
def test_two_pipelines_same_publication(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    first = _post_pipeline(
        api_client,
        premium_wallet,
        feedUrl="https://example.com/a.xml",
        enabled=False,
    )
    second = _post_pipeline(
        api_client,
        premium_wallet,
        feedUrl="https://example.com/b.xml",
        enabled=True,
    )
    assert first.status_code == status.HTTP_201_CREATED
    assert second.status_code == status.HTTP_201_CREATED
    assert first.json()["id"] != second.json()["id"]
    assert first.json()["publicationSeedUid"] == PUB_UID
    assert second.json()["publicationSeedUid"] == PUB_UID

    with _jwt(premium_wallet):
        listed = api_client.get(
            "/api/auto-publish/pipelines",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        clobber = api_client.put(
            f"/api/auto-publish/pipelines/{first.json()['id']}",
            {
                "feedUrl": "https://example.com/a-updated.xml",
                "mappingDocument": MAPPING,
                "enabled": False,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        other = api_client.get(
            f"/api/auto-publish/pipelines/{second.json()['id']}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert listed.status_code == status.HTTP_200_OK
    listed_ids = {row["id"] for row in listed.json()["pipelines"]}
    assert listed_ids == {first.json()["id"], second.json()["id"]}
    assert clobber.status_code == status.HTTP_200_OK
    assert clobber.json()["feedUrl"] == "https://example.com/a-updated.xml"
    assert other.json()["feedUrl"] == "https://example.com/b.xml"
    assert other.json()["enabled"] is True


@pytest.mark.django_db
def test_post_and_get_pipeline_keeps_lookup_entries(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {"sourceId": "rss-title", "propertyName": "title"},
            {
                "sourceId": "rss-author",
                "propertyName": "authors",
                "resolve": "lookup",
                "lookup": {"entries": [{"value": "Mira Chen", "ref": "local_1"}]},
            },
        ],
    }
    res = _post_pipeline(
        api_client,
        premium_wallet,
        mappingDocument=mapping,
        enabled=False,
    )
    assert res.status_code == status.HTTP_201_CREATED
    authors = next(
        m
        for m in res.json()["mappingDocument"]["mappings"]
        if m["propertyName"] == "authors"
    )
    assert authors["resolve"] == "lookup"
    assert authors["lookup"]["entries"] == [
        {"value": "Mira Chen", "refs": ["local_1"]},
    ]

    with _jwt(premium_wallet):
        got = api_client.get(
            f"/api/auto-publish/pipelines/{res.json()['id']}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert got.status_code == status.HTTP_200_OK
    authors_got = next(
        m
        for m in got.json()["mappingDocument"]["mappings"]
        if m["propertyName"] == "authors"
    )
    assert authors_got["lookup"]["entries"][0]["refs"] == ["local_1"]


@pytest.mark.django_db
def test_post_pipeline_keeps_derive_only_slug(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    """0125/0126: derive-only slug has no sourceId and must persist."""
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {"sourceId": "rss-title", "propertyName": "title"},
            {
                "propertyName": "slug",
                "resolve": "derive",
                "derive": {"from": "title", "fallback": True},
            },
            {
                "sourceId": "rss-content:encoded",
                "propertyName": "html",
                "resolve": "assemble",
                "assemble": {"blocks": ["headline", "body"]},
            },
        ],
    }
    res = _post_pipeline(
        api_client,
        premium_wallet,
        mappingDocument=mapping,
        enabled=False,
    )
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()["mappingDocument"]["mappings"]
    slug = next(m for m in body if m["propertyName"] == "slug")
    html = next(m for m in body if m["propertyName"] == "html")
    assert "sourceId" not in slug
    assert slug["resolve"] == "derive"
    assert slug["derive"] == {"from": "title", "fallback": True}
    assert html["resolve"] == "assemble"
    assert html["assemble"]["blocks"] == ["headline", "body"]


@pytest.mark.django_db
def test_post_pipeline_defaults_enabled_false(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    res = _post_pipeline(api_client, premium_wallet)
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["enabled"] is False
    assert FeedPipeline.objects.get(pk=res.json()["id"]).enabled is False


@pytest.mark.django_db
def test_poll_skips_when_disabled(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=False,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
        ) as fetch,
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)

    assert created == 0
    fetch.assert_not_called()
    delay.assert_not_called()
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 0


@pytest.mark.django_db
def test_poll_skips_duplicate_item_key(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    item = {
        "title": "One",
        "guid": "https://example.com/one",
        "link": "https://example.com/one",
        "content:encoded": "<p>Hi</p>",
    }
    key = item_key_for(item)
    FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=key,
        item_title="One",
        raw_item=item,
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )

    xml = "<rss><channel><title>t</title></channel></rss>"
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value=xml,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)

    assert created == 0
    delay.assert_not_called()
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 1


@pytest.mark.django_db
def test_two_pipelines_same_item_key_are_independent(premium_wallet: str) -> None:
    first = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/a.xml",
        mapping_document=MAPPING,
        enabled=True,
    )
    second = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/a.xml",
        mapping_document=MAPPING,
        enabled=True,
    )
    item = {
        "title": "Shared",
        "guid": "https://example.com/shared",
        "link": "https://example.com/shared",
        "content:encoded": "<p>Hi</p>",
    }
    FeedItemRun.objects.create(
        pipeline=first,
        item_key=item_key_for(item),
        item_title="Shared",
        raw_item=item,
        status=FeedItemRun.Status.SEALED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(second)

    assert created == 1
    delay.assert_called_once()
    assert FeedItemRun.objects.filter(pipeline=second).count() == 1


@pytest.mark.django_db
def test_poll_creates_new_run_and_enqueues_map(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    item = {
        "title": "Fresh",
        "guid": "https://example.com/fresh",
        "content:encoded": "<p>Body</p>",
    }
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)

    assert created == 1
    run = FeedItemRun.objects.get(pipeline=pipeline)
    assert run.status == FeedItemRun.Status.DETECTED
    delay.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_runs_list_empty_without_pipeline(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = api_client.get(
            f"/api/auto-publish/pipelines/{PUB_UID}/runs",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"runs": []}


@pytest.mark.django_db
def test_pipeline_test_requires_auth(api_client: APIClient) -> None:
    res = api_client.post(
        f"/api/auto-publish/pipelines/{PUB_UID}/test",
        {"itemIndex": 0},
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_pipeline_test_requires_premium(api_client: APIClient) -> None:
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        res = api_client.post(
            f"/api/auto-publish/pipelines/{PUB_UID}/test",
            {"itemIndex": 0},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_pipeline_test_not_found(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = api_client.post(
            f"/api/auto-publish/pipelines/{PUB_UID}/test",
            {"itemIndex": 0},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_pipeline_test_happy_path_no_seal(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=False,
    )
    item = {
        "title": "Sample",
        "guid": "https://example.com/sample",
        "link": "https://example.com/sample",
        "content:encoded": "<p>Body</p>",
    }
    bag = {
        "title": "Sample",
        "slug": "sample",
        "html": "<p>Body</p>",
        "publication": PUB_UID,
    }
    with (
        mock.patch(
            "permapress_api.billing.auth.verify_billing_jwt",
            return_value=premium_wallet,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch(
            "permapress_api.auto_publish.services.compose_property_bag",
            return_value=bag,
        ) as compose,
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish_delay,
        mock.patch(
            "permapress_api.auto_publish.publish_client.publish_property_bag",
        ) as publish_bag,
    ):
        res = api_client.post(
            f"/api/auto-publish/pipelines/{pipeline.id}/test",
            {"itemIndex": 0},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert set(body) == {
        "run",
        "bag",
        "skipped",
        "missing",
        "message",
        "outcome",
        "reason",
        "field",
        "unmet",
        "update",
    }
    # Only for an item already published (0269).
    assert body["update"] is None
    assert body["outcome"] == "publish"
    assert [body["reason"], body["field"], body["unmet"]] == [None, None, None]
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 1
    assert body["message"] is None
    assert body["bag"] == bag
    assert body["run"]["status"] == "Tested"
    assert body["run"]["seedUid"] is None
    assert body["run"]["itemTitle"] == "Sample"
    assert body["run"]["error"] is None
    assert body["run"]["itemKey"].startswith("__test__:")
    compose.assert_called_once()
    publish_delay.assert_not_called()
    publish_bag.assert_not_called()
    run = FeedItemRun.objects.get(pk=body["run"]["id"])
    assert run.status == FeedItemRun.Status.TESTED
    assert run.seed_uid == ""


@pytest.mark.django_db
def test_pipeline_test_resolve_failure_returns_tested_with_error(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=False,
    )
    item = {
        "title": "Broken",
        "guid": "https://example.com/broken",
        "link": "https://example.com/broken",
    }
    with (
        mock.patch(
            "permapress_api.billing.auth.verify_billing_jwt",
            return_value=premium_wallet,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch(
            "permapress_api.auto_publish.services.compose_property_bag",
            side_effect=ValueError("Could not extract this URL."),
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish_delay,
    ):
        res = api_client.post(
            f"/api/auto-publish/pipelines/{pipeline.id}/test",
            {"itemIndex": 0},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )

    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["bag"] is None
    assert body["run"]["status"] == "Tested"
    assert body["run"]["error"] == "Could not extract this URL."
    assert body["outcome"] == "fail"
    assert body["reason"] == "Could not extract this URL."
    assert body["run"]["seedUid"] is None
    publish_delay.assert_not_called()


@pytest.mark.django_db
def test_pipeline_test_does_not_block_later_poll(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    item = {
        "title": "Live",
        "guid": "https://example.com/live",
        "link": "https://example.com/live",
        "content:encoded": "<p>Hi</p>",
    }
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch(
            "permapress_api.auto_publish.services.compose_property_bag",
            return_value={"title": "Live", "publication": PUB_UID},
        ),
    ):
        dry_run_pipeline_item(pipeline, fetcher=Fetcher(), item_index=0)

    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)

    assert created == 1
    delay.assert_called_once()
    statuses = set(
        FeedItemRun.objects.filter(pipeline=pipeline).values_list("status", flat=True),
    )
    assert FeedItemRun.Status.TESTED in statuses
    assert FeedItemRun.Status.DETECTED in statuses


@pytest.mark.django_db
def test_automation_prepare_confirm_roundtrip(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    managed = "0x00000000000000000000000000000000000000aa"
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        prep = api_client.post(
            "/api/auto-publish/automation/prepare",
            {"managedAddress": managed},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        assert prep.status_code == status.HTTP_200_OK
        body = prep.json()
        assert body["managedAddress"] == managed
        assert body["sessionKeyAddress"].startswith("0x")
        assert body["needsEnroll"] is True

        confirm = api_client.post(
            "/api/auto-publish/automation/confirm",
            {
                "sessionKeyAddress": body["sessionKeyAddress"],
                "authorizationUid": "0x" + ("ab" * 32),
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        assert confirm.status_code == status.HTTP_200_OK
        confirmed = confirm.json()
        assert confirmed["status"] == "active"
        assert confirmed["needsEnroll"] is False

        status_res = api_client.get(
            "/api/auto-publish/automation",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        assert status_res.status_code == status.HTTP_200_OK
        assert status_res.json()["status"] == "active"


OLD_EXECUTOR = "0x0000000000000000000000000000000000000e01"
NEW_EXECUTOR = "0x0000000000000000000000000000000000000E02"


def _active_grant(
    wallet: str,
    managed: str,
    executor: str | None,
) -> PublishAutomationGrant:
    grant = prepare_grant(
        wallet=wallet,
        managed_address=managed,
        executor_address=executor,
    )
    return confirm_grant(
        wallet=wallet,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + ("cd" * 32),
    )


@pytest.mark.django_db
def test_prepare_keeps_a_grant_for_the_same_executor(premium_wallet: str) -> None:
    managed = "0x00000000000000000000000000000000000000aa"
    active = _active_grant(premium_wallet, managed, OLD_EXECUTOR)
    assert active.executor_address == OLD_EXECUTOR

    again = prepare_grant(
        wallet=premium_wallet,
        managed_address=managed,
        executor_address=OLD_EXECUTOR.upper().replace("0X", "0x"),
    )
    assert again.session_key_address == active.session_key_address
    assert again.status == PublishAutomationGrant.Status.ACTIVE


@pytest.mark.django_db
def test_prepare_rotates_a_grant_enrolled_for_another_executor(
    premium_wallet: str,
) -> None:
    """A session key's only approved target is its executor: a new one needs a key."""
    managed = "0x00000000000000000000000000000000000000aa"
    active = _active_grant(premium_wallet, managed, OLD_EXECUTOR)

    rotated = prepare_grant(
        wallet=premium_wallet,
        managed_address=managed,
        executor_address=NEW_EXECUTOR,
    )
    assert rotated.session_key_address != active.session_key_address
    assert rotated.status == PublishAutomationGrant.Status.PENDING_ENROLL
    assert rotated.executor_address == NEW_EXECUTOR.lower()
    assert rotated.authorization_uid == ""


@pytest.mark.django_db
def test_prepare_rotates_a_grant_with_no_recorded_executor(premium_wallet: str) -> None:
    managed = "0x00000000000000000000000000000000000000aa"
    active = _active_grant(premium_wallet, managed, None)
    assert active.executor_address == ""

    # Older clients send no executor: keep the grant as before.
    kept = prepare_grant(wallet=premium_wallet, managed_address=managed)
    assert kept.session_key_address == active.session_key_address

    rotated = prepare_grant(
        wallet=premium_wallet,
        managed_address=managed,
        executor_address=NEW_EXECUTOR,
    )
    assert rotated.status == PublishAutomationGrant.Status.PENDING_ENROLL


@pytest.mark.django_db
def test_automation_prepare_takes_and_checks_the_executor(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    managed = "0x00000000000000000000000000000000000000aa"
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        bad = api_client.post(
            "/api/auto-publish/automation/prepare",
            {"managedAddress": managed, "executorAddress": "nope"},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        assert bad.status_code == status.HTTP_400_BAD_REQUEST

        prep = api_client.post(
            "/api/auto-publish/automation/prepare",
            {"managedAddress": managed, "executorAddress": NEW_EXECUTOR},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
        assert prep.status_code == status.HTTP_200_OK
        assert prep.json()["executorAddress"] == NEW_EXECUTOR.lower()


@pytest.mark.django_db
def test_publish_run_sends_the_grant_executor(premium_wallet: str) -> None:
    managed = "0x00000000000000000000000000000000000000bb"
    _active_grant(premium_wallet, managed, NEW_EXECUTOR)
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k-exec",
        item_title="T",
        property_bag={"title": "T", "publication": PUB_UID},
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    with mock.patch(
        "permapress_api.auto_publish.services.publish_property_bag",
        return_value={"outcome": "sealed", "seedUid": "0x" + ("11" * 32)},
    ) as pub:
        publish_run(run.id)
    assert pub.call_args.kwargs["executor_address"] == NEW_EXECUTOR.lower()


@pytest.mark.django_db
def test_publish_run_requires_active_grant(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k1",
        item_title="T",
        property_bag={"title": "T", "publication": PUB_UID},
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert "grant" in run.error.lower()


@pytest.mark.django_db
def test_publish_run_calls_feed_publish(premium_wallet: str) -> None:
    managed = "0x00000000000000000000000000000000000000bb"
    grant = prepare_grant(wallet=premium_wallet, managed_address=managed)
    confirm_grant(
        wallet=premium_wallet,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + ("cd" * 32),
    )
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k2",
        item_title="Sealed",
        property_bag={"title": "Sealed", "publication": PUB_UID},
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    with mock.patch(
        "permapress_api.auto_publish.services.publish_property_bag",
        return_value={"outcome": "sealed", "seedUid": "0x" + ("11" * 32)},
    ) as pub:
        publish_run(run.id)
        pub.assert_called_once()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.seed_uid.startswith("0x")


def _queued_run(wallet: str, key: str = "k-queued") -> FeedItemRun:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=key,
        item_title="Queued",
        property_bag={"title": "Queued", "publication": PUB_UID},
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )


def test_publish_feed_item_has_its_own_queue() -> None:
    # Only celerypublishworker consumes it, so other tasks never wait behind a send.
    from django.conf import settings  # noqa: PLC0415

    route = settings.CELERY_TASK_ROUTES[
        "permapress_api.auto_publish.tasks.publish_feed_item"
    ]
    assert route == {"queue": "feed_publish"}


@pytest.mark.django_db
def test_publish_run_marks_the_run_publishing_before_it_calls_the_sidecar(
    premium_wallet: str,
) -> None:
    managed = "0x00000000000000000000000000000000000000bb"
    _active_grant(premium_wallet, managed, NEW_EXECUTOR)
    run = _queued_run(premium_wallet)
    seen: list[str] = []

    def publish(**_kwargs: object) -> dict[str, str]:
        seen.append(FeedItemRun.objects.get(pk=run.pk).status)
        return {"outcome": "sealed", "seedUid": "0x" + ("11" * 32)}

    with mock.patch(
        "permapress_api.auto_publish.services.publish_property_bag",
        side_effect=publish,
    ):
        publish_run(run.id)
    assert seen == [FeedItemRun.Status.PUBLISHING]
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED


@pytest.mark.django_db
def test_cancel_takes_a_queued_run_out_and_the_worker_skips_it(
    premium_wallet: str,
) -> None:
    run = _queued_run(premium_wallet)
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = APIClient().post(
            f"/api/auto-publish/pipelines/{run.pipeline_id}/runs/{run.id}/cancel",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["run"]["status"] == "held"
    assert res.json()["run"]["error"] == "Taken out of the queue."
    with mock.patch(
        "permapress_api.auto_publish.services.publish_property_bag",
    ) as pub:
        publish_run(run.id)
    pub.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD


@pytest.mark.django_db
def test_cancel_is_refused_once_publishing(premium_wallet: str) -> None:
    run = _queued_run(premium_wallet)
    run.status = FeedItemRun.Status.PUBLISHING
    run.save()
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = APIClient().post(
            f"/api/auto-publish/pipelines/{run.pipeline_id}/runs/{run.id}/cancel",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_409_CONFLICT
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.PUBLISHING


def _rich_html() -> str:
    return "<p>" + ("Body text. " * 40) + "</p>"


@pytest.mark.django_db
def test_map_run_does_not_silently_extract_thin_html(premium_wallet: str) -> None:
    """0113/0114: teaser html stays; extract only when resolve is mapped."""
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="thin-1",
        item_title="Thin",
        raw_item={
            "title": "Thin",
            "link": "https://example.com/posts/thin",
            "content:encoded": "<p>Teaser</p>",
        },
        status=FeedItemRun.Status.DETECTED,
    )
    mapped = {
        "title": "Thin",
        "html": "<p>Teaser</p>",
    }
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value=mapped,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.extract_article",
        ) as extract,
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as delay,
    ):
        map_run(run.id)
        extract.assert_not_called()
        delay.assert_called_once_with(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["html"] == "<p>Teaser</p>"
    assert run.property_bag["publication"] == PUB_UID


@pytest.mark.django_db
def test_map_run_resolve_extract_pair(premium_wallet: str) -> None:
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {"sourceId": "rss-title", "propertyName": "title"},
            {
                "propertyName": "slug",
                "resolve": "derive",
                "derive": {"from": "title", "fallback": True},
            },
            {
                "sourceId": "rss-link",
                "propertyName": "html",
                "resolve": "extract",
            },
        ],
    }
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=mapping,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="resolve-1",
        item_title="Resolve",
        raw_item={
            "title": "Resolve",
            "link": "https://example.com/posts/resolve",
        },
        status=FeedItemRun.Status.DETECTED,
    )
    extracted = {"html": _rich_html()}
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "Resolve"},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.classify_url",
            return_value={"class": "html", "contentType": "text/html"},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.extract_article",
            return_value=extracted,
        ) as extract,
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as delay,
    ):
        map_run(run.id)
        extract.assert_called_once_with("https://example.com/posts/resolve")
        delay.assert_called_once_with(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["html"] == extracted["html"]
    assert run.property_bag["importUrl"] == "https://example.com/posts/resolve"


@pytest.mark.django_db
def test_map_run_resolve_file_pair(premium_wallet: str) -> None:
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {"sourceId": "rss-title", "propertyName": "title"},
            {
                "propertyName": "slug",
                "resolve": "derive",
                "derive": {"from": "title", "fallback": True},
            },
            {"sourceId": "rss-content:encoded", "propertyName": "html"},
            {
                "sourceId": "rss-enclosure",
                "propertyName": "featureImage",
                "resolve": "file",
            },
        ],
    }
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=mapping,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="file-1",
        item_title="File",
        raw_item={
            "title": "File",
            "content:encoded": "<p>Body.</p>",
            "enclosure": "https://cdn.example.com/hero.jpg",
        },
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "File", "html": "<p>Body.</p>"},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.classify_url",
            return_value={"class": "image", "contentType": "image/jpeg"},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.fetch_remote_file",
            return_value={
                "base64": "AAAA",
                "contentType": "image/jpeg",
                "finalUrl": "https://cdn.example.com/hero.jpg",
            },
        ),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["featureImage"] == "data:image/jpeg;base64,AAAA"
    assert run.property_bag["importUrl"] == "https://cdn.example.com/hero.jpg"


@pytest.mark.django_db
def test_map_run_resolve_type_mismatch_fails(premium_wallet: str) -> None:
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {
                "sourceId": "rss-link",
                "propertyName": "featureImage",
                "resolve": "file",
            },
        ],
    }
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=mapping,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="mismatch-1",
        item_title="Mismatch",
        raw_item={"link": "https://example.com/posts/page"},
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.classify_url",
            return_value={"class": "html", "contentType": "text/html"},
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as delay,
    ):
        map_run(run.id)
        delay.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert "page" in (run.error or "").lower()


@pytest.mark.django_db
def test_map_run_resolve_probe_failure_is_not_a_page(premium_wallet: str) -> None:
    mapping = {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {
                "sourceId": "rss-enclosure",
                "propertyName": "featureImage",
                "resolve": "file",
            },
        ],
    }
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=mapping,
        enabled=True,
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="refused-1",
        item_title="Refused",
        raw_item={"enclosure": {"url": "https://example.com/media/1.png"}},
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={},
        ),
        mock.patch(
            "permapress_api.auto_publish.services.classify_url",
            return_value={
                "class": "unknown",
                "contentType": "",
                "error": "URL host is not allowed",
            },
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as delay,
    ):
        map_run(run.id)
        delay.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.error == "Could not fetch this file."


WHEN_NEWS = {
    "join": "all",
    "conditions": [{"field": "rss-category", "op": "is", "value": "News"}],
}


@pytest.mark.django_db
def test_create_pipeline_stores_publish_when(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    res = _post_pipeline(api_client, premium_wallet, publishWhen=WHEN_NEWS)
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()
    assert body["publishWhen"]["join"] == "all"
    assert body["publishWhen"]["conditions"][0]["field"] == "rss-category"
    stored = FeedPipeline.objects.get(pk=body["id"])
    assert stored.publish_when["conditions"][0]["value"] == "News"


def _put_pipeline(api_client: APIClient, wallet: str, pipeline_id: int, **body: object):
    with _jwt(wallet):
        return api_client.put(
            f"/api/auto-publish/pipelines/{pipeline_id}",
            {
                "feedUrl": "https://example.com/rss.xml",
                "mappingDocument": MAPPING,
                **body,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_pause_without_publish_when_keeps_it(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    created = _post_pipeline(
        api_client,
        premium_wallet,
        publishWhen=WHEN_NEWS,
        enabled=True,
    ).json()
    paused = _put_pipeline(api_client, premium_wallet, created["id"], enabled=False)
    assert paused.status_code == status.HTTP_200_OK
    assert paused.json()["enabled"] is False
    assert paused.json()["publishWhen"]["conditions"][0]["value"] == "News"
    stored = FeedPipeline.objects.get(pk=created["id"])
    assert stored.publish_when["conditions"][0]["value"] == "News"


@pytest.mark.django_db
def test_put_with_empty_publish_when_clears_it(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    created = _post_pipeline(api_client, premium_wallet, publishWhen=WHEN_NEWS).json()
    cleared = _put_pipeline(
        api_client,
        premium_wallet,
        created["id"],
        enabled=False,
        publishWhen=None,
    )
    assert cleared.status_code == status.HTTP_200_OK
    assert cleared.json()["publishWhen"]["conditions"] == []


@pytest.mark.django_db
def test_connected_at_is_set_only_when_turned_on(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    created = _post_pipeline(api_client, premium_wallet, enabled=True).json()
    pipeline_id = created["id"]
    first_on = FeedPipeline.objects.get(pk=pipeline_id).connected_at
    assert first_on is not None

    # An update while on is not a new "on since".
    _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=True)
    assert FeedPipeline.objects.get(pk=pipeline_id).connected_at == first_on

    _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=False)
    _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=True)
    assert FeedPipeline.objects.get(pk=pipeline_id).connected_at > first_on


@pytest.mark.django_db
def test_create_pipeline_rejects_unknown_when_op(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    res = _post_pipeline(
        api_client,
        premium_wallet,
        publishWhen={
            "join": "all",
            "conditions": [{"field": "rss-category", "op": "equals", "value": "News"}],
        },
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_poll_skips_when_before_item_key(premium_wallet: str) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        publish_when=WHEN_NEWS,
        enabled=True,
    )
    news = {
        "title": "News item",
        "guid": "https://example.com/news",
        "category": "News",
        "content:encoded": "<p>Hi</p>",
    }
    opinion = {
        "title": "Opinion item",
        "guid": "https://example.com/opinion",
        "category": "Opinion",
        "content:encoded": "<p>Hi</p>",
    }
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[news, opinion],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)

    assert created == 1
    delay.assert_called_once()
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 1
    assert (
        FeedItemRun.objects.filter(
            pipeline=pipeline,
            item_key=item_key_for(opinion),
        ).exists()
        is False
    )

    pipeline.publish_when = {
        "join": "any",
        "conditions": [
            {"field": "rss-category", "op": "is", "value": "News"},
            {"field": "rss-category", "op": "is", "value": "Opinion"},
        ],
    }
    pipeline.save(update_fields=["publish_when"])
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[news, opinion],
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay2,
    ):
        created_again = poll_pipeline(pipeline)

    assert created_again == 1
    delay2.assert_called_once()
    assert FeedItemRun.objects.filter(
        pipeline=pipeline,
        item_key=item_key_for(opinion),
    ).exists()


@pytest.mark.django_db
def test_pipeline_test_skipped_when_does_not_match(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        publish_when=WHEN_NEWS,
        enabled=False,
    )
    item = {
        "title": "Opinion",
        "guid": "https://example.com/op",
        "category": "Opinion",
        "content:encoded": "<p>Hi</p>",
    }
    with (
        _jwt(premium_wallet),
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[item],
        ),
    ):
        res = api_client.post(
            f"/api/auto-publish/pipelines/{pipeline.id}/test",
            {"itemIndex": 0},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "skipped": True,
        "message": None,
        "outcome": "skip",
        "reason": None,
        "field": None,
        "unmet": [0],
    }
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 0


def _poll_with(pipeline: FeedPipeline, items: list[dict]) -> tuple[int, mock.Mock]:
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=items,
        ),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        created = poll_pipeline(pipeline)
    return created, delay


OLD_ITEMS = [
    {"title": "Old 1", "guid": "urn:old:1", "content:encoded": "<p>1</p>"},
    {"title": "Old 2", "guid": "urn:old:2", "content:encoded": "<p>2</p>"},
]
NEW_ITEM = {"title": "New", "guid": "urn:new:1", "content:encoded": "<p>New</p>"}


@pytest.mark.django_db
def test_turn_on_at_create_does_not_seal_existing_items(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    empty_feed_at_turn_on.return_value = [{"guid": "urn:old:1"}, {"guid": "urn:old:2"}]
    created = _post_pipeline(api_client, premium_wallet, enabled=True).json()
    pipeline = FeedPipeline.objects.get(pk=created["id"])
    assert pipeline.baseline_item_keys == ["urn:old:1", "urn:old:2"]

    count, delay = _poll_with(pipeline, OLD_ITEMS)
    assert count == 0
    delay.assert_not_called()
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 0

    count, delay = _poll_with(pipeline, [NEW_ITEM, *OLD_ITEMS])
    assert count == 1
    assert FeedItemRun.objects.get(pipeline=pipeline).item_key == "urn:new:1"


@pytest.mark.django_db
def test_repeated_create_returns_one_pipeline(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    empty_feed_at_turn_on.return_value = [{"guid": "urn:old:1"}]
    first = _post_pipeline(
        api_client,
        premium_wallet,
        enabled=True,
        createKey="draft-1",
    )
    assert first.status_code == status.HTTP_201_CREATED

    # An item arrives before the repeat. Reading the feed again would baseline it,
    # and Auto-publish would never publish it (0149).
    empty_feed_at_turn_on.reset_mock()
    empty_feed_at_turn_on.return_value = [{"guid": "urn:new:1"}, {"guid": "urn:old:1"}]
    again = _post_pipeline(
        api_client,
        premium_wallet,
        enabled=True,
        createKey="draft-1",
    )

    assert again.status_code == status.HTTP_200_OK
    assert again.json()["id"] == first.json()["id"]
    empty_feed_at_turn_on.assert_not_called()
    pipeline = FeedPipeline.objects.get()
    assert pipeline.baseline_item_keys == ["urn:old:1"]

    count, _ = _poll_with(pipeline, [NEW_ITEM, *OLD_ITEMS[:1]])
    assert count == 1
    assert FeedItemRun.objects.get(pipeline=pipeline).item_key == "urn:new:1"


@pytest.mark.django_db
def test_repeat_during_the_first_baseline_read_returns_one_pipeline(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    def first_finishes_meanwhile(_url: str) -> list[dict[str, str]]:
        FeedPipeline.objects.create(
            publication_seed_uid=PUB_UID,
            wallet_address=premium_wallet,
            create_key="draft-1",
            feed_url="https://example.com/rss.xml",
            enabled=True,
            baseline_item_keys=["urn:old:1"],
        )
        return [{"guid": "urn:new:1"}, {"guid": "urn:old:1"}]

    empty_feed_at_turn_on.side_effect = first_finishes_meanwhile
    res = _post_pipeline(api_client, premium_wallet, enabled=True, createKey="draft-1")

    assert res.status_code == status.HTTP_200_OK
    assert FeedPipeline.objects.get().baseline_item_keys == ["urn:old:1"]


@pytest.mark.django_db
def test_create_key_is_per_create_so_a_feed_may_be_mapped_twice(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    # 0128: the same publication and feed with another map is a second pipeline.
    for key in ("draft-1", "draft-2"):
        res = _post_pipeline(api_client, premium_wallet, createKey=key)
        assert res.status_code == status.HTTP_201_CREATED
    # No key, as a client older than the key sends: every POST creates.
    for _ in range(2):
        res = _post_pipeline(api_client, premium_wallet)
        assert res.status_code == status.HTTP_201_CREATED
    assert list(
        FeedPipeline.objects.order_by("id").values_list("create_key", flat=True),
    ) == ["draft-1", "draft-2", "", ""]


@pytest.mark.django_db
def test_create_key_belongs_to_a_wallet(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address="0x0000000000000000000000000000000000000002",
        create_key="draft-1",
        feed_url="https://example.com/rss.xml",
    )
    res = _post_pipeline(api_client, premium_wallet, createKey="draft-1")
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["id"] != FeedPipeline.objects.earliest("id").id


@pytest.mark.django_db
def test_create_key_is_unique_in_the_database(premium_wallet: str) -> None:
    fields = {
        "publication_seed_uid": PUB_UID,
        "wallet_address": premium_wallet,
        "feed_url": "https://example.com/rss.xml",
        "create_key": "draft-1",
    }
    FeedPipeline.objects.create(**fields)
    with pytest.raises(IntegrityError), transaction.atomic():
        FeedPipeline.objects.create(**fields)


@pytest.mark.django_db
def test_create_rejects_a_create_key_that_is_not_a_short_string(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    for key in (7, "k" * 129):
        res = _post_pipeline(api_client, premium_wallet, createKey=key)
        assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert not FeedPipeline.objects.exists()


@pytest.mark.django_db
def test_save_paused_reads_no_baseline(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    created = _post_pipeline(api_client, premium_wallet, enabled=False)
    assert created.status_code == status.HTTP_201_CREATED
    empty_feed_at_turn_on.assert_not_called()


@pytest.mark.django_db
def test_items_that_arrive_while_paused_are_missed(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    empty_feed_at_turn_on.return_value = [{"guid": "urn:old:1"}, {"guid": "urn:old:2"}]
    pipeline_id = _post_pipeline(api_client, premium_wallet, enabled=True).json()["id"]
    _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=False)

    # NEW_ITEM is published to the feed while paused, then the author turns on.
    empty_feed_at_turn_on.return_value = [
        {"guid": "urn:new:1"},
        {"guid": "urn:old:1"},
        {"guid": "urn:old:2"},
    ]
    res = _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=True)
    assert res.status_code == status.HTTP_200_OK

    pipeline = FeedPipeline.objects.get(pk=pipeline_id)
    count, delay = _poll_with(pipeline, [NEW_ITEM, *OLD_ITEMS])
    assert count == 0
    delay.assert_not_called()


@pytest.mark.django_db
def test_turn_on_refused_when_feed_cannot_be_read(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    pipeline_id = _post_pipeline(api_client, premium_wallet, enabled=False).json()["id"]
    empty_feed_at_turn_on.side_effect = httpx.HTTPStatusError(
        "503",
        request=httpx.Request("GET", "https://example.com/rss.xml"),
        response=httpx.Response(503),
    )

    res = _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=True)
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json()["error"] == (
        "Couldn't read the feed: it answered 503. Turning on needs to see "
        "which items are already there, so it stayed off."
    )
    pipeline = FeedPipeline.objects.get(pk=pipeline_id)
    assert pipeline.enabled is False
    assert pipeline.connected_at is None

    created = _post_pipeline(api_client, premium_wallet, enabled=True)
    assert created.status_code == status.HTTP_502_BAD_GATEWAY
    assert FeedPipeline.objects.count() == 1


@pytest.mark.django_db
def test_update_while_on_keeps_baseline_unless_feed_changes(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    empty_feed_at_turn_on.return_value = [{"guid": "urn:old:1"}]
    pipeline_id = _post_pipeline(
        api_client,
        premium_wallet,
        enabled=True,
        feedUrl="https://example.com/rss.xml",
    ).json()["id"]
    assert empty_feed_at_turn_on.call_count == 1

    _put_pipeline(api_client, premium_wallet, pipeline_id, enabled=True)
    assert empty_feed_at_turn_on.call_count == 1

    empty_feed_at_turn_on.return_value = [{"guid": "urn:other:1"}]
    _put_pipeline(
        api_client,
        premium_wallet,
        pipeline_id,
        enabled=True,
        feedUrl="https://example.com/other.xml",
    )
    assert empty_feed_at_turn_on.call_count == 2  # noqa: PLR2004
    pipeline = FeedPipeline.objects.get(pk=pipeline_id)
    assert pipeline.baseline_item_keys == ["urn:other:1"]


@pytest.mark.django_db
def test_baseline_ignores_when(
    api_client: APIClient,
    premium_wallet: str,
    empty_feed_at_turn_on: mock.Mock,
) -> None:
    """An old item When skipped at Turn on must not seal after When changes."""
    opinion = {
        "title": "Opinion",
        "guid": "urn:opinion:1",
        "category": "Opinion",
        "content:encoded": "<p>Hi</p>",
    }
    empty_feed_at_turn_on.return_value = [{"guid": "urn:opinion:1"}]
    pipeline_id = _post_pipeline(
        api_client,
        premium_wallet,
        enabled=True,
        publishWhen=WHEN_NEWS,
    ).json()["id"]
    _put_pipeline(
        api_client,
        premium_wallet,
        pipeline_id,
        enabled=True,
        publishWhen=None,
    )

    pipeline = FeedPipeline.objects.get(pk=pipeline_id)
    count, _ = _poll_with(pipeline, [opinion])
    assert count == 0


@pytest.mark.django_db
def test_pipeline_reports_poll_interval_from_beat(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    from django.core.management import call_command  # noqa: PLC0415

    created = _post_pipeline(api_client, premium_wallet).json()
    assert created["pollIntervalMinutes"] is None

    call_command("setup_feed_poll_schedule")
    with _jwt(premium_wallet):
        got = api_client.get(
            f"/api/auto-publish/pipelines/{created['id']}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert got.json()["pollIntervalMinutes"] == 10  # noqa: PLR2004


def _check(api_client: APIClient, wallet: str, pipeline_id: int):
    with _jwt(wallet):
        return api_client.post(
            f"/api/auto-publish/pipelines/{pipeline_id}/check",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_check_now_refused_while_paused(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline_id = _post_pipeline(api_client, premium_wallet).json()["id"]
    res = _check(api_client, premium_wallet, pipeline_id)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "Turn on to check the feed."


@pytest.mark.django_db
def test_check_now_polls_once_per_cooldown(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline_id = _post_pipeline(api_client, premium_wallet, enabled=True).json()["id"]
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[NEW_ITEM],
        ) as parse,
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay,
    ):
        first = _check(api_client, premium_wallet, pipeline_id)
        second = _check(api_client, premium_wallet, pipeline_id)

    assert first.status_code == status.HTTP_200_OK
    assert first.json()["created"] == 1
    assert first.json()["pipeline"]["lastPolledAt"] is not None
    assert first.json()["pipeline"]["checkCooldownSeconds"] == 120  # noqa: PLR2004
    delay.assert_called_once()

    assert second.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "nextCheckAt" in second.json()
    assert int(second["Retry-After"]) > 0
    assert parse.call_count == 1


@pytest.mark.django_db
def test_check_now_counts_a_recent_beat_poll(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    from django.utils import timezone  # noqa: PLC0415

    pipeline_id = _post_pipeline(api_client, premium_wallet, enabled=True).json()["id"]
    FeedPipeline.objects.filter(pk=pipeline_id).update(last_polled_at=timezone.now())
    res = _check(api_client, premium_wallet, pipeline_id)
    assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS


def _pipeline_with(premium_wallet: str, extra: list[dict]) -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=premium_wallet,
        feed_url="https://example.com/rss",
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [
                {"sourceId": "rss-title", "propertyName": "title"},
                {
                    "propertyName": "slug",
                    "resolve": "derive",
                    "derive": {"from": "title", "fallback": True},
                },
                *extra,
            ],
        },
        enabled=True,
    )


@pytest.mark.django_db
def test_map_run_item_without_enclosure_publishes_without_image(
    premium_wallet: str,
) -> None:
    """A file row for an item with no enclosure leaves featureImage empty."""
    pipeline = _pipeline_with(
        premium_wallet,
        [
            {"sourceId": "rss-content:encoded", "propertyName": "html"},
            {
                "sourceId": "rss-enclosure-0",
                "propertyName": "featureImage",
                "resolve": "file",
            },
        ],
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="no-enclosure",
        item_title="No image",
        raw_item={"title": "No image", "content:encoded": "<p>Body.</p>"},
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "No image", "html": "<p>Body.</p>"},
        ),
        mock.patch("permapress_api.auto_publish.services.classify_url") as classify,
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER, run.error
    assert run.property_bag is not None
    assert not run.property_bag.get("featureImage")
    classify.assert_not_called()
    publish.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_map_run_extract_without_link_is_held(premium_wallet: str) -> None:
    """A required property whose resolve row has no URL is held with a sentence."""
    pipeline = _pipeline_with(
        premium_wallet,
        [{"sourceId": "rss-link", "propertyName": "html", "resolve": "extract"}],
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="no-link",
        item_title="No link",
        raw_item={"title": "No link", "guid": "urn:no-link"},
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "No link"},
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.error == "Missing html: this item has no link."
    publish.assert_not_called()


def test_publish_task_outlives_the_sidecar_timeout() -> None:
    """Celery must not cut a publish off before the sidecar's own timeout (60 s did)."""
    from django.conf import settings  # noqa: PLC0415

    from permapress_api.auto_publish.tasks import publish_feed_item  # noqa: PLC0415

    assert publish_feed_item.soft_time_limit > settings.FEED_PUBLISH_TIMEOUT_SECONDS
    assert publish_feed_item.time_limit > publish_feed_item.soft_time_limit


def _delete_pipeline(api_client: APIClient, wallet: str, pipeline_id: int):
    with _jwt(wallet):
        return api_client.delete(
            f"/api/auto-publish/pipelines/{pipeline_id}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


def _saved_pipeline(wallet: str, **overrides: object) -> FeedPipeline:
    return FeedPipeline.objects.create(
        wallet_address=wallet,
        publication_seed_uid=PUB_UID,
        feed_url="https://example.com/rss.xml",
        mapping_document=MAPPING,
        **overrides,
    )


@pytest.mark.django_db
def test_delete_pipeline_removes_it_and_its_runs(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = _saved_pipeline(premium_wallet, enabled=True)
    FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        status=FeedItemRun.Status.SEALED,
    )
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_204_NO_CONTENT
    assert not FeedPipeline.objects.filter(pk=pipeline.pk).exists()
    assert not FeedItemRun.objects.filter(item_key="a").exists()


def test_delete_pipeline_requires_auth(api_client: APIClient) -> None:
    res = api_client.delete("/api/auto-publish/pipelines/1")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_delete_pipeline_of_another_wallet_is_forbidden(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = _saved_pipeline(premium_wallet)
    other = "0x0000000000000000000000000000000000000002"
    res = _delete_pipeline(api_client, other, pipeline.pk)
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert FeedPipeline.objects.filter(pk=pipeline.pk).exists()


@pytest.mark.django_db
def test_delete_pipeline_of_another_chain_is_not_found(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    pipeline = _saved_pipeline(premium_wallet, chain_id=1)
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert FeedPipeline.objects.filter(pk=pipeline.pk).exists()


@pytest.mark.django_db
def test_delete_pipeline_needs_no_premium(api_client: APIClient) -> None:
    pipeline = _saved_pipeline(WALLET)
    res = _delete_pipeline(api_client, WALLET, pipeline.pk)
    assert res.status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.django_db
@pytest.mark.parametrize(
    "run_status",
    [
        FeedItemRun.Status.DETECTED,
        FeedItemRun.Status.MAPPED,
        FeedItemRun.Status.AWAITING_SIGNER,
        FeedItemRun.Status.PUBLISHING,
    ],
)
def test_delete_pipeline_waits_for_a_run_in_flight(
    api_client: APIClient,
    premium_wallet: str,
    run_status: str,
) -> None:
    pipeline = _saved_pipeline(premium_wallet)
    FeedItemRun.objects.create(pipeline=pipeline, item_key="a", status=run_status)
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["error"] == "A post is publishing. Try again when it finishes."
    assert FeedItemRun.objects.filter(pipeline=pipeline).count() == 1


@pytest.mark.django_db
def test_delete_pipeline_passes_a_run_past_its_time(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    """A dead worker's run can't keep a pipeline forever (0263)."""
    pipeline = _saved_pipeline(premium_wallet)
    long_ago = timezone.now() - timedelta(hours=1)
    FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        status=FeedItemRun.Status.PUBLISHING,
        created_at=long_ago,
        queued_at=long_ago,
        publishing_at=long_ago,
    )
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_204_NO_CONTENT


@pytest.mark.django_db
def test_delete_pipeline_waits_for_a_publish_that_queued_long_ago(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    """A queue can hold a run for hours; its publish starts at the claim (0263)."""
    pipeline = _saved_pipeline(premium_wallet)
    long_ago = timezone.now() - timedelta(hours=1)
    FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        status=FeedItemRun.Status.PUBLISHING,
        created_at=long_ago,
        queued_at=long_ago,
        publishing_at=timezone.now(),
    )
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_409_CONFLICT


@pytest.mark.django_db
def test_publish_worker_stamps_its_claim(premium_wallet: str) -> None:
    pipeline = _saved_pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    publish_run(run.id)
    run.refresh_from_db()
    assert run.publishing_at is not None


@pytest.mark.django_db
def test_tasks_skip_a_run_deleted_with_its_pipeline() -> None:
    map_run(999_999)
    publish_run(999_999)


@pytest.mark.django_db
def test_poll_survives_a_delete_during_the_fetch(premium_wallet: str) -> None:
    pipeline = _saved_pipeline(premium_wallet, enabled=True)

    def deleted_meanwhile(_url: str) -> str:
        FeedPipeline.objects.filter(pk=pipeline.pk).delete()
        return "<rss><channel></channel></rss>"

    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            side_effect=deleted_meanwhile,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=[],
        ),
    ):
        assert poll_pipeline(pipeline) == 0


@pytest.mark.django_db
def test_delete_pipeline_a_re_publish_is_using_is_409(
    api_client: APIClient,
    premium_wallet: str,
) -> None:
    from permapress_api.auto_publish.models import Migration  # noqa: PLC0415

    pipeline = _saved_pipeline(premium_wallet)
    migration = Migration.objects.create(
        wallet_address=premium_wallet,
        pipeline=pipeline,
        publication_seed_uid=PUB_UID,
        source_url="https://example.com/",
        scope="https://example.com/",
        status=Migration.Status.INSPECTING,
    )
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert "Re-publish" in res.json()["error"]

    # A finished Re-publish lets go of it.
    migration.status = Migration.Status.CANCELLED
    migration.save()
    res = _delete_pipeline(api_client, premium_wallet, pipeline.pk)
    assert res.status_code == status.HTTP_204_NO_CONTENT
    migration.refresh_from_db()
    assert migration.pipeline is None
