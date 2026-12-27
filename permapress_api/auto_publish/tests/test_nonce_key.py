"""Try again lands once: every publish of a run goes out under its host nonce key.

feed-publish (stubbed here) reads the chain; these cover what Django does with each
outcome. The sidecar's own tests cover how it reads them (services/feed-publish/test/).
"""

from __future__ import annotations

import json
from unittest import mock

import httpx
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.publish_client import lookup_nonce_key
from permapress_api.auto_publish.publish_client import publish_property_bag
from permapress_api.auto_publish.publish_client import read_block
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.site_migration.inspect import run_publication
from permapress_api.auto_publish.tests.conftest import CHAIN_BLOCK
from permapress_api.billing.models import Subscription

WALLET = "0x0000000000000000000000000000000000000003"
MANAGED = "0x00000000000000000000000000000000000000bb"
OTHER_MANAGED = "0x00000000000000000000000000000000000000cc"
PUB_UID = "pub-seed-uid-nonce-001"
NEW_PUB_UID = "pub-seed-uid-nonce-002"
SEED_UID = "0x" + ("11" * 32)
OTHER_UID = "0x" + ("22" * 32)
TX = "0x" + ("aa" * 32)
PART_TX = "0x" + ("a1" * 32)
USED_BLOCK = 900
NEXT_BLOCK = 1_500
MAPPING = {
    "version": 1,
    "sourceKind": "rss",
    "mappings": [{"sourceId": "rss-title", "propertyName": "title"}],
}
BAG = {"title": "T", "slug": "t", "html": "<p>T</p>"}
# The run's item has title "T", so this When no longer passes it.
FAILS_WHEN = {
    "join": "all",
    "conditions": [{"field": "rss-title", "op": "is-not", "value": "T"}],
}

PUBLISH = "permapress_api.auto_publish.services.publish_property_bag"
LOOKUP = "permapress_api.auto_publish.services.lookup_nonce_key"
QUEUE = "permapress_api.auto_publish.tasks.publish_feed_item.delay"


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_nonce_test",
        stripe_subscription_id="sub_nonce_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    grant = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    confirm_grant(
        wallet=WALLET,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + ("cd" * 32),
    )
    return WALLET


def _run(wallet: str, **fields) -> FeedItemRun:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid=PUB_UID,
        wallet_address=wallet,
        feed_url="https://example.com/rss",
        mapping_document=MAPPING,
        enabled=True,
    )
    fields.setdefault("status", FeedItemRun.Status.AWAITING_SIGNER)
    fields.setdefault("property_bag", BAG)
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="ep1",
        item_title="T",
        raw_item={"title": "T"},
        **fields,
    )


def _used_key(wallet: str, **fields) -> FeedItemRun:
    """A run whose first try under run:<id>:1 went out and failed or timed out."""
    fields.setdefault("status", FeedItemRun.Status.FAILED)
    fields.setdefault("error", "Publish timed out after 240s in creatingAttestations")
    return _run(wallet, nonce_from_block=USED_BLOCK, nonce_sender=MANAGED, **fields)


def _sealed(uid: str = SEED_UID) -> dict:
    return {"outcome": "sealed", "seedUid": uid}


# —— The first publish ——


@pytest.mark.django_db
def test_first_publish_saves_its_block_and_sender_before_sending(
    premium_wallet: str,
) -> None:
    run = _run(premium_wallet)
    seen: list[tuple] = []

    def publish(**kwargs):
        saved = FeedItemRun.objects.get(pk=run.pk)
        seen.append((saved.nonce_from_block, saved.nonce_sender, kwargs))
        return _sealed()

    with mock.patch(PUBLISH, side_effect=publish):
        publish_run(run.id)
    (block, sender, kwargs) = seen[0]
    assert block == CHAIN_BLOCK
    assert sender == MANAGED
    assert kwargs["nonce_key"] == f"run:{run.id}:1"
    assert kwargs["from_block"] == CHAIN_BLOCK
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.seed_uid == SEED_UID


@pytest.mark.django_db
def test_a_timeout_keeps_the_key_and_its_block(premium_wallet: str) -> None:
    run = _run(premium_wallet)
    with mock.patch(PUBLISH, side_effect=httpx.ReadTimeout("timed out")):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.publish_try == 1
    assert run.nonce_from_block == CHAIN_BLOCK
    assert run.nonce_sender == MANAGED


@pytest.mark.django_db
def test_an_unknown_outcome_keeps_the_key(premium_wallet: str) -> None:
    run = _run(premium_wallet)
    with mock.patch(
        PUBLISH,
        side_effect=RuntimeError("We can't tell whether this post was published."),
    ):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.publish_try == 1
    assert run.nonce_from_block == CHAIN_BLOCK


@pytest.mark.django_db
def test_a_block_that_cant_be_read_sends_nothing(
    premium_wallet: str,
    chain_block: mock.MagicMock,
) -> None:
    run = _run(premium_wallet)
    chain_block.side_effect = RuntimeError("RPC down")
    with mock.patch(PUBLISH) as pub:
        publish_run(run.id)
    pub.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.nonce_from_block is None


# —— A publish under a key that was used ——


@pytest.mark.django_db
def test_a_try_under_a_used_key_keeps_its_block(
    premium_wallet: str,
    chain_block: mock.MagicMock,
) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.AWAITING_SIGNER)
    with mock.patch(PUBLISH, return_value=_sealed()) as pub:
        publish_run(run.id)
    chain_block.assert_not_called()
    assert pub.call_args.kwargs["nonce_key"] == f"run:{run.id}:1"
    assert pub.call_args.kwargs["from_block"] == USED_BLOCK


@pytest.mark.django_db
def test_a_spent_key_that_sealed_marks_the_run_sealed(premium_wallet: str) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.AWAITING_SIGNER)
    landed = {"outcome": "sealed", "seedUid": OTHER_UID, "transactionHash": TX}
    with mock.patch(PUBLISH, return_value=landed):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.seed_uid == OTHER_UID


@pytest.mark.django_db
def test_a_spent_key_that_reverted_publishes_under_the_next_key(
    premium_wallet: str,
    chain_block: mock.MagicMock,
) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.AWAITING_SIGNER)
    chain_block.return_value = NEXT_BLOCK
    with mock.patch(
        PUBLISH,
        side_effect=[{"outcome": "reverted", "transactionHash": TX}, _sealed()],
    ) as pub:
        publish_run(run.id)
    keys = [(c.kwargs["nonce_key"], c.kwargs["from_block"]) for c in pub.call_args_list]
    assert keys == [(f"run:{run.id}:1", USED_BLOCK), (f"run:{run.id}:2", NEXT_BLOCK)]
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.publish_try == 2  # noqa: PLR2004
    assert run.nonce_from_block == NEXT_BLOCK


@pytest.mark.django_db
def test_a_spent_key_with_several_posts_goes_to_a_person(premium_wallet: str) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.AWAITING_SIGNER)
    landed = {
        "outcome": "needs_check",
        "seedUids": [SEED_UID, OTHER_UID],
        "transactionHash": TX,
        "error": "The UserOp under this run's nonce key attested 2 new Posts.",
    }
    with mock.patch(PUBLISH, return_value=landed):
        publish_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.needs_check is True
    assert run.seed_uid == ""
    assert SEED_UID in run.error
    assert OTHER_UID in run.error
    assert TX in run.error


def _partial() -> dict:
    return {
        "outcome": "partial",
        "partsLanded": 1,
        "transactionHash": PART_TX,
        "transactionHashes": [PART_TX],
        "error": "Part 1 of the publish under this run's nonce key landed.",
    }


@pytest.mark.django_db
def test_parts_a_publish_cant_continue_go_to_a_person_and_keep_the_key(
    premium_wallet: str,
) -> None:
    # Only a sidecar older than Seed 0.8.4 answers /publish with `partial`.
    run = _used_key(premium_wallet, status=FeedItemRun.Status.AWAITING_SIGNER)
    with mock.patch(PUBLISH, return_value=_partial()) as pub:
        publish_run(run.id)
    # Not sent again under the next key: a new Post beside the parts would be a
    # second Seed.
    pub.assert_called_once()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert run.needs_check is True
    assert run.seed_uid == ""
    assert run.publish_try == 1
    assert run.nonce_from_block == USED_BLOCK
    assert "can't send the rest" in run.error
    assert PART_TX in run.error


@pytest.mark.django_db
def test_a_new_managed_account_starts_the_key_over(
    premium_wallet: str,
    chain_block: mock.MagicMock,
) -> None:
    run = _run(
        premium_wallet,
        nonce_from_block=USED_BLOCK,
        nonce_sender=OTHER_MANAGED,
    )
    with mock.patch(PUBLISH, return_value=_sealed()) as pub:
        publish_run(run.id)
    chain_block.assert_called_once()
    assert pub.call_args.kwargs["from_block"] == CHAIN_BLOCK
    run.refresh_from_db()
    assert run.nonce_sender == MANAGED


# —— Try again asks the chain first (map_run) ——


def _map(run: FeedItemRun, landed: dict | Exception):
    lookup = mock.patch(
        LOOKUP,
        **(
            {"side_effect": landed}
            if isinstance(landed, Exception)
            else {"return_value": landed}
        ),
    )
    with (
        lookup as look,
        mock.patch(
            "permapress_api.auto_publish.services.compose_property_bag",
            return_value=dict(BAG),
        ),
        mock.patch(QUEUE) as queue,
    ):
        map_run(run.id)
    run.refresh_from_db()
    return look, queue


@pytest.mark.django_db
def test_nothing_landed_maps_and_publishes_under_the_same_key(
    premium_wallet: str,
) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    look, queue = _map(run, {"outcome": "none"})
    look.assert_called_once_with(
        managed_address=MANAGED,
        nonce_key=f"run:{run.id}:1",
        from_block=USED_BLOCK,
    )
    queue.assert_called_once_with(run.id)
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.publish_try == 1
    assert run.nonce_from_block == USED_BLOCK


@pytest.mark.django_db
def test_a_landed_seal_marks_the_run_sealed_without_mapping(
    premium_wallet: str,
) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    _look, queue = _map(run, {"outcome": "sealed", "seedUid": SEED_UID})
    queue.assert_not_called()
    assert run.status == FeedItemRun.Status.SEALED
    assert run.seed_uid == SEED_UID


@pytest.mark.django_db
def test_a_landed_revert_raises_the_try_and_publishes(premium_wallet: str) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    _look, queue = _map(run, {"outcome": "reverted", "transactionHash": TX})
    queue.assert_called_once_with(run.id)
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.publish_try == 2  # noqa: PLR2004
    assert run.nonce_key == f"run:{run.id}:2"
    assert run.nonce_from_block is None


@pytest.mark.django_db
def test_a_landed_part_publishes_the_rest_under_the_same_key(
    premium_wallet: str,
) -> None:
    # Seed 0.8.4: feed-publish's kept database sends the parts left under the same key.
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    _look, queue = _map(run, _partial())
    queue.assert_called_once_with(run.id)
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.needs_check is False
    assert run.publish_try == 1
    assert run.nonce_key == f"run:{run.id}:1"
    assert run.nonce_from_block == USED_BLOCK


@pytest.mark.django_db
def test_a_landed_puzzle_goes_to_a_person_and_try_again_is_refused(
    premium_wallet: str,
) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    _look, queue = _map(
        run,
        {"outcome": "needs_check", "seedUids": [], "transactionHash": TX},
    )
    queue.assert_not_called()
    assert run.needs_check is True
    assert run.status == FeedItemRun.Status.FAILED
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=premium_wallet,
    ):
        res = APIClient().post(
            f"/api/auto-publish/pipelines/{run.pipeline_id}/runs/{run.id}/retry",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert "Support needs to check" in res.json()["error"]


@pytest.mark.django_db
def test_a_chain_that_cant_be_read_publishes_nothing(premium_wallet: str) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    _look, queue = _map(run, RuntimeError("RPC down"))
    queue.assert_not_called()
    assert run.status == FeedItemRun.Status.FAILED
    assert "earlier try" in run.error
    assert run.nonce_from_block == USED_BLOCK


@pytest.mark.django_db
def test_a_run_that_never_published_asks_nothing(premium_wallet: str) -> None:
    run = _run(premium_wallet, status=FeedItemRun.Status.DETECTED)
    look, queue = _map(run, {"outcome": "none"})
    look.assert_not_called()
    queue.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_try_again_on_a_used_key_leaves_when_to_the_worker(
    premium_wallet: str,
) -> None:
    # The item no longer passes When, but its earlier try landed: sealed, not skipped.
    run = _used_key(premium_wallet)
    FeedPipeline.objects.filter(pk=run.pipeline_id).update(publish_when=FAILS_WHEN)
    with (
        mock.patch(
            "permapress_api.billing.auth.verify_billing_jwt",
            return_value=premium_wallet,
        ),
        mock.patch(
            "permapress_api.auto_publish.tasks.map_feed_item.delay",
        ) as map_delay,
    ):
        res = APIClient().post(
            f"/api/auto-publish/pipelines/{run.pipeline_id}/runs/{run.id}/retry",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    map_delay.assert_called_once_with(run.id)
    _map(run, {"outcome": "sealed", "seedUid": SEED_UID})
    assert run.status == FeedItemRun.Status.SEALED


@pytest.mark.django_db
def test_a_used_key_with_nothing_landed_still_honours_when(premium_wallet: str) -> None:
    run = _used_key(premium_wallet, status=FeedItemRun.Status.DETECTED)
    FeedPipeline.objects.filter(pk=run.pipeline_id).update(publish_when=FAILS_WHEN)
    _look, queue = _map(run, {"outcome": "none"})
    queue.assert_not_called()
    assert run.status == FeedItemRun.Status.SKIPPED


# —— The feed's publication changed after a try went out ——


def _try_again_elsewhere(run: FeedItemRun, landed: dict | Exception):
    """The feed changes publication, then the owner presses Try again on the run."""
    FeedPipeline.objects.filter(pk=run.pipeline_id).update(
        publication_seed_uid=NEW_PUB_UID,
    )
    run = FeedItemRun.objects.get(pk=run.pk)
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay"):
        retry_run(run)
    outcome = (
        {"side_effect": landed}
        if isinstance(landed, Exception)
        else {"return_value": landed}
    )
    with (
        mock.patch(LOOKUP, **outcome),
        mock.patch(
            "permapress_api.auto_publish.services.apply_mapping",
            side_effect=lambda **_: dict(BAG),
        ),
        mock.patch(QUEUE),
    ):
        map_run(run.pk)
    return FeedItemRun.objects.get(pk=run.pk)


def _sent_to_the_old_publication(wallet: str) -> FeedItemRun:
    return _used_key(wallet, property_bag={**BAG, "publication": PUB_UID})


@pytest.mark.django_db
def test_a_late_seal_counts_for_the_publication_it_was_sent_to(
    premium_wallet: str,
) -> None:
    run = _try_again_elsewhere(
        _sent_to_the_old_publication(premium_wallet),
        _sealed(),
    )
    assert run.status == FeedItemRun.Status.SEALED
    assert run_publication(run) == PUB_UID


@pytest.mark.django_db
def test_a_try_under_a_used_key_goes_where_the_first_one_did(
    premium_wallet: str,
) -> None:
    # feed-publish continues the Post it sent under the key, whatever this bag says,
    # and a send still pending may land before this one.
    run = _try_again_elsewhere(
        _sent_to_the_old_publication(premium_wallet),
        {"outcome": "none"},
    )
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER, run.error
    with mock.patch(PUBLISH, return_value=_sealed()) as pub:
        publish_run(run.pk)
    assert pub.call_args.kwargs["property_bag"]["publication"] == PUB_UID
    run = FeedItemRun.objects.get(pk=run.pk)
    assert run.status == FeedItemRun.Status.SEALED
    assert run_publication(run) == PUB_UID


@pytest.mark.django_db
def test_a_lookup_that_fails_keeps_the_publication_for_the_next_try(
    premium_wallet: str,
) -> None:
    run = _try_again_elsewhere(
        _sent_to_the_old_publication(premium_wallet),
        RuntimeError("RPC down"),
    )
    assert run.status == FeedItemRun.Status.FAILED
    assert run_publication(run) == PUB_UID
    run = _try_again_elsewhere(run, _sealed())
    assert run_publication(run) == PUB_UID


@pytest.mark.django_db
def test_a_reverted_try_leaves_the_item_to_the_new_publication(
    premium_wallet: str,
) -> None:
    # It attested nothing and can't land any more; the next key has sent nothing.
    run = _try_again_elsewhere(
        _sent_to_the_old_publication(premium_wallet),
        {"outcome": "reverted", "transactionHash": TX},
    )
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER, run.error
    assert run.property_bag is not None
    assert run.property_bag["publication"] == NEW_PUB_UID


@pytest.mark.django_db
def test_an_item_never_sent_goes_to_the_new_publication(premium_wallet: str) -> None:
    run = _run(
        premium_wallet,
        status=FeedItemRun.Status.FAILED,
        property_bag={**BAG, "publication": PUB_UID},
    )
    assert run_publication(run) == PUB_UID  # the feed's own, until it changes
    run = _try_again_elsewhere(run, AssertionError("nothing to look up"))
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER, run.error
    assert run_publication(run) == NEW_PUB_UID


# —— The feed-publish client ——


def _transport(responses: list[httpx.Response], sent: list[dict]):
    real_client = httpx.Client

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append({"path": request.url.path, **json.loads(request.content)})
        return responses.pop(0)

    transport = httpx.MockTransport(handler)
    return mock.patch(
        "permapress_api.auto_publish.publish_client.httpx.Client",
        side_effect=lambda **kw: real_client(transport=transport, **kw),
    )


def test_client_reads_the_block() -> None:
    sent: list[dict] = []
    with _transport([httpx.Response(200, json={"blockNumber": 4321})], sent):
        assert read_block() == 4321  # noqa: PLR2004
    assert sent[0]["path"] == "/block"


def test_client_looks_up_a_key() -> None:
    sent: list[dict] = []
    body = {"outcome": "reverted", "transactionHash": TX}
    with _transport([httpx.Response(200, json=body)], sent):
        landed = lookup_nonce_key(
            managed_address=MANAGED,
            nonce_key="run:7:1",
            from_block=900,
        )
    assert landed == body
    assert sent[0]["path"] == "/lookup"
    assert sent[0]["nonceKey"] == "run:7:1"
    assert sent[0]["fromBlock"] == 900  # noqa: PLR2004


def test_client_sends_the_key_with_every_publish() -> None:
    sent: list[dict] = []
    with _transport(
        [httpx.Response(200, json={"outcome": "sealed", "seedUid": SEED_UID})],
        sent,
    ):
        out = publish_property_bag(
            managed_address=MANAGED,
            session_key={"sessionKeyPrivateKey": "0x" + ("ab" * 32)},
            property_bag=BAG,
            nonce_key="run:7:1",
            from_block=900,
        )
    assert out == {"outcome": "sealed", "seedUid": SEED_UID}
    assert sent[0]["nonceKey"] == "run:7:1"
    assert sent[0]["fromBlock"] == 900  # noqa: PLR2004


@pytest.mark.parametrize(
    "body",
    [
        {
            "outcome": "reverted",
            "code": "NONCE_KEY_SPENT",
            "transactionHash": TX,
            "alreadyLanded": True,
        },
        {
            "outcome": "partial",
            "code": "NONCE_KEY_SPENT",
            "partsLanded": 2,
            "transactionHash": TX,
            "transactionHashes": [PART_TX, TX],
            "error": "Parts 1 to 2 landed",
        },
        {
            "outcome": "needs_check",
            "code": "NONCE_KEY_SPENT",
            "seedUids": [SEED_UID, OTHER_UID],
            "transactionHash": TX,
            "error": "2 new Posts",
        },
    ],
)
def test_client_reports_a_spent_key_instead_of_raising(body: dict) -> None:
    sent: list[dict] = []
    with _transport([httpx.Response(409, json=body)], sent):
        out = publish_property_bag(
            managed_address=MANAGED,
            session_key={"sessionKeyPrivateKey": "0x" + ("ab" * 32)},
            property_bag=BAG,
            nonce_key="run:7:1",
            from_block=900,
        )
    assert out["outcome"] == body["outcome"]
    assert out.get("seedUids") == body.get("seedUids")
    assert out.get("transactionHashes") == body.get("transactionHashes")


def test_client_raises_on_an_unknown_outcome() -> None:
    sent: list[dict] = []
    body = {
        "outcome": "unknown",
        "code": "ATTESTATION_OUTCOME_UNKNOWN",
        "error": "We can't tell whether this post was published.",
    }
    with (
        _transport([httpx.Response(502, json=body)], sent),
        pytest.raises(RuntimeError, match="can't tell"),
    ):
        publish_property_bag(
            managed_address=MANAGED,
            session_key={"sessionKeyPrivateKey": "0x" + ("ab" * 32)},
            property_bag=BAG,
            nonce_key="run:7:1",
            from_block=900,
        )
