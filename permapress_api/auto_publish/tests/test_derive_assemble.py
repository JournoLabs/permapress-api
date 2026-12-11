"""Server derive / assemble apply, the held gate, and Try again (0125-0127, 0147)."""

from __future__ import annotations

import json
from pathlib import Path
from unittest import mock

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.derive_assemble import apply_derive_assemble
from permapress_api.auto_publish.derive_assemble import slugify
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import compose_property_bag
from permapress_api.auto_publish.services import map_run
from permapress_api.billing.models import Subscription

PUB_UID = "pub-seed-uid-derive-001"
WALLET = "0x0000000000000000000000000000000000000002"
FIXTURE = Path(__file__).parent / "fixtures" / "derive_assemble_parity.json"
PARITY = json.loads(FIXTURE.read_text())["cases"]

DERIVE_ASSEMBLE_MAPPING = {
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


@pytest.fixture(autouse=True)
def archive_calls():
    """Stands in for feed-ingest /archive; records what Django sent it.

    The sidecar's own test (services/feed-ingest/test/archive.test.js) checks that
    /archive turns each fixture input into the html the SPA seals.
    """
    calls: list[dict] = []

    def fake(*, head: dict, body: str) -> str:
        calls.append({"head": head, "body": body})
        return f"<archive>{head.get('title', '')}|{body}</archive>"

    with mock.patch(
        "permapress_api.auto_publish.derive_assemble.assemble_archive",
        side_effect=fake,
    ):
        yield calls


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_derive_test",
        stripe_subscription_id="sub_derive_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


def _pipeline(wallet: str, *, enabled: bool = True, **extra) -> FeedPipeline:
    extra.setdefault("mapping_document", DERIVE_ASSEMBLE_MAPPING)
    return FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=wallet,
        feed_url="https://example.com/rss",
        enabled=enabled,
        **extra,
    )


# —— Parity with the SPA helper ——


@pytest.mark.parametrize("case", PARITY, ids=[c["name"] for c in PARITY])
def test_apply_matches_spa_helper(case: dict, archive_calls: list[dict]) -> None:
    expected = case["expected"]
    out = apply_derive_assemble(
        dict(case["sidecarBag"]),
        case["rawItem"],
        case["mappingDocument"],
    )
    assert out.get("slug") == expected["slug"]
    if expected["archiveInput"] is None:
        assert archive_calls == []
        assert out.get("html") == expected["html"]
    else:
        # Same input as the SPA, so /archive (the SPA's code) writes the same bytes.
        assert archive_calls == [expected["archiveInput"]]


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("Humanity\u2019s U.S.A. Caf\u00e9", "humanitys-usa-cafe"),
        ("   ", "item"),
        ("---", "item"),
        ("A" * 80, "a" * 64),
    ],
)
def test_slugify_matches_imprint(raw: str, expected: str) -> None:
    assert slugify(raw) == expected


# —— Production compose applies them ——


@pytest.mark.django_db
def test_compose_applies_derive_and_assemble(
    premium_wallet: str,
    archive_calls: list[dict],
) -> None:
    pipeline = _pipeline(premium_wallet)
    raw = {"title": "The Case for Paper", "content:encoded": "<p>Body.</p>"}
    sidecar_bag = {
        "title": "The Case for Paper",
    }  # resolve:* edges skipped by the sidecar
    with mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        return_value=sidecar_bag,
    ):
        bag = compose_property_bag(pipeline, raw)
    assert bag["slug"] == "the-case-for-paper"
    assert archive_calls == [
        {"head": {"title": "The Case for Paper"}, "body": "<p>Body.</p>"},
    ]
    assert bag["html"] == "<archive>The Case for Paper|<p>Body.</p></archive>"
    assert bag["publication"] == PUB_UID


# —— A post is dated by its feed item (0259) ——


def _compose_dated(wallet: str, raw_item: dict, sidecar_bag: dict) -> dict:
    with mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        return_value=sidecar_bag,
    ):
        return compose_property_bag(_pipeline(wallet), raw_item)


@pytest.mark.django_db
def test_item_date_fills_a_map_with_no_date_edge(premium_wallet: str) -> None:
    raw = {
        "title": "Old post",
        "content:encoded": "<p>Body.</p>",
        "isoDate": "2020-09-28T23:30:00.000Z",
        "pubDate": "Tue, 29 Sep 2020 01:30:00 +0200",
    }
    bag = _compose_dated(premium_wallet, raw, {"title": "Old post"})
    assert bag["datePublished"] == "2020-09-28T23:30:00.000Z"


@pytest.mark.django_db
def test_item_date_falls_back_to_pub_date(premium_wallet: str) -> None:
    raw = {"title": "Old post", "pubDate": "Tue, 29 Sep 2020 01:30:00 +0200"}
    bag = _compose_dated(premium_wallet, raw, {"title": "Old post"})
    assert bag["datePublished"] == "Tue, 29 Sep 2020 01:30:00 +0200"


@pytest.mark.django_db
def test_mapped_date_stands(premium_wallet: str) -> None:
    raw = {"title": "Old post", "isoDate": "2020-09-28T23:30:00.000Z"}
    bag = _compose_dated(
        premium_wallet,
        raw,
        {"title": "Old post", "datePublished": "2019-01-02"},
    )
    assert bag["datePublished"] == "2019-01-02"


@pytest.mark.django_db
def test_item_without_a_date_stays_undated(premium_wallet: str) -> None:
    bag = _compose_dated(premium_wallet, {"title": "Old post"}, {"title": "Old post"})
    assert "datePublished" not in bag


@pytest.mark.django_db
def test_retry_dates_the_post_from_its_item(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="old",
        item_title="Old post",
        raw_item={
            "title": "Old post",
            "content:encoded": "<p>Body.</p>",
            "isoDate": "2020-09-28T23:30:00.000Z",
        },
        status=FeedItemRun.Status.HELD,
    )
    with (
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay"),
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "Old post"},
        ),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        res = _retry(APIClient(), premium_wallet, pipeline, run)
        assert res.status_code == status.HTTP_200_OK
        map_run(run.id)
    run.refresh_from_db()
    assert run.property_bag["datePublished"] == "2020-09-28T23:30:00.000Z"


# —— map_run holds instead of sealing half-filled ——


@pytest.mark.django_db
def test_map_run_holds_item_without_body(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep14",
        item_title="Episode 14",
        raw_item={"title": "Episode 14", "link": "https://example.com/ep14"},
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "Episode 14"},
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.error == "Missing html: this item has no content:encoded."
    publish.assert_not_called()


@pytest.mark.django_db
def test_map_run_publishes_complete_item(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="full",
        item_title="Full",
        raw_item={"title": "Full", "content:encoded": "<p>Body.</p>"},
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            return_value={"title": "Full"},
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    publish.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_map_run_holds_unmapped_title(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [{"sourceId": "rss-content:encoded", "propertyName": "html"}],
        },
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="untitled",
        raw_item={"content:encoded": "<p>Body.</p>"},
    )
    with mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        return_value={"html": "<p>Body.</p>"},
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.error == "Missing title, slug. Every post needs a title, slug and html."


# —— Try again ——


def _retry(client: APIClient, wallet: str, pipeline: FeedPipeline, run: FeedItemRun):
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=wallet,
    ):
        return client.post(
            f"/api/auto-publish/pipelines/{pipeline.id}/runs/{run.id}/retry",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_retry_requeues_held_run_with_same_key(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep14",
        raw_item={"title": "Episode 14"},
        status=FeedItemRun.Status.HELD,
        error="Missing html: this item has no content:encoded.",
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.map_feed_item.delay",
    ) as map_delay:
        res = _retry(APIClient(), premium_wallet, pipeline, run)
    assert res.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.DETECTED
    assert run.error == ""
    assert run.item_key == "ep14"
    map_delay.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_retry_refuses_while_paused(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep14",
        status=FeedItemRun.Status.HELD,
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.map_feed_item.delay",
    ) as map_delay:
        res = _retry(APIClient(), premium_wallet, pipeline, run)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "Turn the automation on to try this item again."
    map_delay.assert_not_called()


@pytest.mark.django_db
def test_retry_refuses_sealed_run(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="done",
        status=FeedItemRun.Status.SEALED,
        seed_uid="0xabc",
    )
    res = _retry(APIClient(), premium_wallet, pipeline, run)
    assert res.status_code == status.HTTP_409_CONFLICT
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED


@pytest.mark.django_db
def test_retry_skips_item_that_no_longer_passes_when(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        publish_when={
            "join": "all",
            "conditions": [
                {"field": "rss-category", "op": "is-not", "value": "Podcast"},
            ],
        },
    )
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep14",
        raw_item={"title": "Episode 14", "category": "Podcast"},
        status=FeedItemRun.Status.HELD,
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.map_feed_item.delay",
    ) as map_delay:
        res = _retry(APIClient(), premium_wallet, pipeline, run)
    assert res.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SKIPPED
    map_delay.assert_not_called()
