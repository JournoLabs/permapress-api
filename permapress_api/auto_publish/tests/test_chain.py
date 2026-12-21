"""Pipelines and automation grants are scoped to settings.CHAIN_ID (permapress 0156)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import httpx
import pytest
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.anchors import anchor_run
from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.publish_client import publish_property_bag
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.tasks import poll_all_feed_pipelines
from permapress_api.billing.models import Subscription

OP_SEPOLIA = 11155420
FORK = 31337
WALLET = "0x0000000000000000000000000000000000000001"
MANAGED = "0x00000000000000000000000000000000000000bb"
QUEUE_PUBLISH = "permapress_api.auto_publish.tasks.publish_feed_item.delay"


@pytest.fixture(autouse=True)
def _default_chain(settings) -> None:
    # Pin the unset default so a twin env (CHAIN_ID=31337) doesn't leak in.
    settings.CHAIN_ID = OP_SEPOLIA


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_chain_test",
        stripe_subscription_id="sub_chain_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


def _pipeline(wallet: str, *, chain_id: int | None = None, **extra) -> FeedPipeline:
    fields = {
        "publication_seed_uid": "pub-seed-uid-chain",
        "wallet_address": wallet,
        "feed_url": "https://example.com/rss",
        "mapping_document": {"version": 1, "mappings": []},
        "enabled": True,
        **extra,
    }
    if chain_id is not None:
        fields["chain_id"] = chain_id
    return FeedPipeline.objects.create(**fields)


def _active_grant(wallet: str) -> PublishAutomationGrant:
    grant = prepare_grant(wallet=wallet, managed_address=MANAGED)
    return confirm_grant(
        wallet=wallet,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + ("cd" * 32),
    )


@pytest.mark.django_db
def test_new_rows_take_the_configured_chain(premium_wallet: str) -> None:
    assert _pipeline(premium_wallet).chain_id == OP_SEPOLIA
    with override_settings(CHAIN_ID=FORK):
        assert _pipeline(premium_wallet).chain_id == FORK
        assert _active_grant(premium_wallet).chain_id == FORK


@pytest.mark.django_db
def test_another_chains_pipeline_is_not_found(premium_wallet: str) -> None:
    mine = _pipeline(premium_wallet)
    other = _pipeline(premium_wallet, chain_id=FORK)
    client = APIClient()
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        listed = client.get(
            "/api/auto-publish/pipelines",
            HTTP_AUTHORIZATION="Bearer t",
        )
        missing = client.get(
            f"/api/auto-publish/pipelines/{other.id}",
            HTTP_AUTHORIZATION="Bearer t",
        )
    assert [p["id"] for p in listed.json()["pipelines"]] == [mine.id]
    assert missing.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_beat_polls_only_this_chain(premium_wallet: str) -> None:
    mine = _pipeline(premium_wallet)
    _pipeline(premium_wallet, chain_id=FORK)
    with mock.patch(
        "permapress_api.auto_publish.tasks.poll_feed_pipeline.apply_async",
    ) as dispatch:
        poll_all_feed_pipelines()
    assert [call.kwargs["args"][0] for call in dispatch.call_args_list] == [mine.id]


@pytest.mark.django_db
def test_a_grant_per_chain(premium_wallet: str) -> None:
    sepolia = _active_grant(premium_wallet)
    with override_settings(CHAIN_ID=FORK):
        # The OP Sepolia grant doesn't exist here; enrolling makes a second one
        # rather than rotating the first.
        assert get_grant_for_wallet(premium_wallet) is None
        fork = _active_grant(premium_wallet)
    assert fork.pk != sepolia.pk
    assert get_grant_for_wallet(premium_wallet).pk == sepolia.pk
    sepolia.refresh_from_db()
    assert sepolia.status == PublishAutomationGrant.Status.ACTIVE


@pytest.mark.django_db
def test_publish_run_skips_another_chains_run(premium_wallet: str) -> None:
    _active_grant(premium_wallet)
    pipeline = _pipeline(premium_wallet, chain_id=FORK)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k-fork",
        item_title="Fork",
        property_bag={"title": "Fork"},
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    with mock.patch("permapress_api.auto_publish.services.publish_property_bag") as pub:
        publish_run(run.id)
    pub.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SKIPPED
    assert str(FORK) in run.error


@pytest.mark.django_db
def test_map_run_skips_another_chains_run(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, chain_id=FORK)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k-fork-map",
        item_title="Fork",
        raw_item={"title": "Fork"},
        status=FeedItemRun.Status.DETECTED,
    )
    with (
        mock.patch("permapress_api.auto_publish.services._settle_nonce_key") as settle,
        mock.patch(QUEUE_PUBLISH) as queue,
    ):
        map_run(run.id)
    settle.assert_not_called()
    queue.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SKIPPED
    assert str(FORK) in run.error


@pytest.mark.django_db
def test_anchor_run_skips_another_chains_run(premium_wallet: str) -> None:
    _active_grant(premium_wallet)
    pipeline = _pipeline(premium_wallet, chain_id=FORK)
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k-fork-anchor",
        item_title="Fork",
        status=FeedItemRun.Status.SEALED,
        seed_uid="0x" + ("11" * 32),
        nonce_from_block=900,
        nonce_sender=MANAGED,
        anchor_status=FeedItemRun.AnchorStatus.PENDING,
        anchor_next_at=timezone.now() - timedelta(seconds=1),
    )
    with mock.patch("permapress_api.auto_publish.anchors.anchor_publish") as send:
        anchor_run(run.id)
    send.assert_not_called()
    run.refresh_from_db()
    assert run.anchor_status == FeedItemRun.AnchorStatus.STOPPED
    assert run.anchor_error == "other_chain"
    assert run.anchor_tries == 0
    assert run.status == FeedItemRun.Status.SEALED


def test_publish_client_names_the_chain() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert b'"chainId":31337' in request.content.replace(b" ", b"")
        return httpx.Response(200, json={"seedUid": "0x" + ("11" * 32)})

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    with (
        override_settings(CHAIN_ID=FORK),
        mock.patch(
            "permapress_api.auto_publish.publish_client.httpx.Client",
            side_effect=lambda **kw: real_client(transport=transport, **kw),
        ),
    ):
        result = publish_property_bag(
            managed_address=MANAGED,
            session_key={"sessionKeyPrivateKey": "0x" + ("ab" * 32)},
            property_bag={"title": "T"},
            nonce_key="run:1:1",
            from_block=1,
        )
    assert result["seedUid"].startswith("0x")


def test_publish_client_names_the_executor_only_when_known() -> None:
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content.replace(b" ", b""))
        return httpx.Response(200, json={"seedUid": "0x" + ("11" * 32)})

    transport = httpx.MockTransport(handler)
    real_client = httpx.Client
    with mock.patch(
        "permapress_api.auto_publish.publish_client.httpx.Client",
        side_effect=lambda **kw: real_client(transport=transport, **kw),
    ):
        for executor in ("0x0000000000000000000000000000000000000e02", ""):
            publish_property_bag(
                managed_address=MANAGED,
                session_key={"sessionKeyPrivateKey": "0x" + ("ab" * 32)},
                property_bag={"title": "T"},
                nonce_key="run:1:1",
                from_block=1,
                executor_address=executor,
            )
    assert b'"executorAddress":"0x0000000000000000000000000000000000000e02"' in sent[0]
    assert b"executorAddress" not in sent[1]
