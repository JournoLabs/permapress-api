"""A name nobody assigned publishes under a new stand-in (0251).

feed-publish is stubbed: its answers are what landed under a key. Its own tests cover
how it reads the chain (services/feed-publish/test/).
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest import mock

import httpx
import pytest
from django.utils import timezone

from permapress_api.auto_publish.authors import UNASSIGNED_AS_STAND_IN
from permapress_api.auto_publish.authors import resembles
from permapress_api.auto_publish.authors import resolve_item_author
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import StandInMint
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.run_sweep import NOTHING_SENT
from permapress_api.auto_publish.run_sweep import next_queued
from permapress_api.auto_publish.services import item_author
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import parse_unassigned_author
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.services import publish_run
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.services import run_to_dict
from permapress_api.auto_publish.services import settle_stranded_publish
from permapress_api.auto_publish.stand_ins import DAILY_LIMIT
from permapress_api.auto_publish.tests.conftest import CHAIN_BLOCK
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.models import Subscription
from permapress_api.billing.views import capabilities

PUB_UID = "0x" + "a" * 64
MIRA = "0x" + "b" * 64
WALLET = "0x" + "c" * 40


def _document(entries: list[dict[str, Any]], **edge: Any) -> dict[str, Any]:
    return {
        "version": 1,
        "mappings": [
            {
                "propertyName": "authors",
                "resolve": "lookup",
                "sourceId": "creator",
                "lookup": {"entries": entries},
                **edge,
            },
        ],
    }


def _resolve(name: str, document: dict[str, Any]):
    return resolve_item_author(
        item_name=name,
        mapping_document=document,
        unassigned=UNASSIGNED_AS_STAND_IN,
        unassigned_ref="",
        unassigned_name="",
    )


def test_a_new_name_is_minted_at_the_run_turn():
    authors = _resolve("Jane Doe", _document([{"value": "Mira Chen", "refs": [MIRA]}]))
    assert authors.mint == ["Jane Doe"]
    assert authors.held is False
    assert authors.byline == "Jane Doe"


def test_a_name_with_an_entry_mints_nothing():
    authors = _resolve("Mira Chen", _document([{"value": "Mira Chen", "refs": [MIRA]}]))
    assert authors.mint == []
    assert authors.refs == [MIRA]


@pytest.mark.parametrize(
    ("name", "other", "expected"),
    [
        ("J. Okafor", "Jide Okafor", True),
        ("J Okafor", "Jide Okafor", True),
        ("Jide Okafor", "J. Okafor", True),
        ("Tomas Reyes", "Tomás Reyes", True),
        ("K. Okafor", "Jide Okafor", False),
        ("Jane Doe", "Jide Okafor", False),
    ],
)
def test_resembles_is_the_0183_rule(name: str, other: str, *, expected: bool):
    assert resembles(name, other) is expected


def test_a_name_that_looks_like_an_entry_holds():
    document = _document([{"value": "Jide Okafor", "refs": [MIRA]}])
    authors = _resolve("J. Okafor", document)
    assert authors.held is True
    assert authors.mint == []
    assert (
        authors.held_sentence == "J. Okafor looks like Jide Okafor. Say who wrote it."
    )


def test_a_split_name_mints_only_its_unknown_part():
    document = _document(
        [{"value": "Mira Chen", "refs": [MIRA]}],
        split={"separators": ["and"]},
    )
    authors = _resolve("Mira Chen and Jane Doe", document)
    assert authors.mint == ["Jane Doe"]
    assert authors.refs == [MIRA]
    assert authors.byline == "Mira Chen and Jane Doe"


JANE = "0x" + "d" * 64
POST = "0x" + "e" * 64
PUBLISH = "permapress_api.auto_publish.services.publish_property_bag"
LOOKUP = "permapress_api.auto_publish.services.lookup_nonce_key"
Status = FeedItemRun.Status


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture(autouse=True)
def queued():
    """The publish messages sent; each test takes the turns itself."""
    with mock.patch(
        "permapress_api.auto_publish.tasks.publish_feed_item.delay",
    ) as delay:
        yield delay


@pytest.fixture
def pipeline(db) -> FeedPipeline:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_stand_in",
        stripe_subscription_id="sub_stand_in",
        status="active",
        current_period_end=4_000_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    make_grant(WALLET, key_id="kms-key")
    return FeedPipeline.objects.create(
        chain_id=current_chain_id(),
        publication_seed_uid=PUB_UID,
        wallet_address=WALLET,
        feed_url="https://example.com/rss",
        mapping_document=_document([{"value": "Mira Chen", "refs": [MIRA]}]),
        unassigned_author=UNASSIGNED_AS_STAND_IN,
        enabled=True,
    )


def _run(
    pipeline: FeedPipeline,
    creator: str = "Jane Doe",
    key: str = "item-1",
) -> FeedItemRun:
    """A run mapped and queued, as _map_and_queue leaves it."""
    raw = {"title": "The pier inquiry", "creator": creator}
    authors = item_author(pipeline, raw, pipeline_mapping_document(pipeline))
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=key,
        item_title="The pier inquiry",
        raw_item=raw,
        property_bag={"title": "The pier inquiry", "publication": PUB_UID},
        stand_ins_to_mint=authors.mint,
        status=Status.AWAITING_SIGNER,
        queued_at=timezone.now(),
    )


class FeedPublish:
    """Stands in for the sidecar: `answers` are given in turn, an exception raised."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[dict[str, Any]] = []

    def __call__(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(kwargs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return (
            {"outcome": "sealed", "seedUid": answer}
            if isinstance(
                answer,
                str,
            )
            else answer
        )

    @property
    def models(self) -> list[str]:
        return [call.get("model_name") or "Post" for call in self.calls]


def _entries(pipeline: FeedPipeline) -> list[dict[str, Any]]:
    pipeline.refresh_from_db()
    return pipeline_mapping_document(pipeline)["mappings"][0]["lookup"]["entries"]


def _again(run: FeedItemRun) -> None:
    """Try again, mapped and back in the queue."""
    run.refresh_from_db()
    bag = {"title": "The pier inquiry", "publication": PUB_UID}
    with (
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay"),
        mock.patch(
            "permapress_api.auto_publish.services.compose_property_bag",
            return_value=bag,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.missing_required",
            return_value=[],
        ),
    ):
        retry_run(run)
        map_run(run.pk)
    run.refresh_from_db()


# —— The two turns ——


def test_the_first_turn_mints_and_the_second_publishes_the_post(pipeline, queued):
    run = _run(pipeline)
    place = run.queued_at
    sidecar = FeedPublish(JANE, POST)
    with mock.patch(PUBLISH, sidecar):
        assert publish_run(run.pk) is True
        run.refresh_from_db()
        assert (run.status, run.queued_at) == (Status.AWAITING_SIGNER, place)
        assert run.publishing_at is None
        queued.assert_called_once_with(run.pk)
        publish_run(run.pk)
    mint = StandInMint.objects.get()
    first, second = sidecar.calls
    assert first["model_name"] == "Identity"
    assert first["property_bag"] == {"displayName": "Jane Doe", "keptFor": PUB_UID}
    assert first["nonce_key"] == f"stand-in:{mint.pk}:1"
    assert first["from_block"] == CHAIN_BLOCK
    assert second["nonce_key"] == f"run:{run.pk}:1"
    assert second["property_bag"]["authors"] == [JANE]
    run.refresh_from_db()
    assert (run.status, run.seed_uid) == (Status.SEALED, POST)
    assert run_to_dict(run)["newStandIns"] == ["Jane Doe"]
    assert {"value": "Jane Doe", "refs": [JANE]} in _entries(pipeline)


def test_a_minting_run_keeps_its_place_in_line(pipeline):
    first = _run(pipeline)
    _run(pipeline, "Mira Chen", key="item-2")
    with mock.patch(PUBLISH, FeedPublish(JANE)):
        publish_run(first.pk)
    assert next_queued(timezone.now()).pk == first.pk


def test_two_items_by_one_new_name_mint_one_stand_in(pipeline):
    first, second = _run(pipeline), _run(pipeline, key="item-2")
    sidecar = FeedPublish(JANE, POST, POST)
    with mock.patch(PUBLISH, sidecar):
        publish_run(first.pk)
        publish_run(first.pk)
        publish_run(second.pk)
    assert sidecar.models == ["Identity", "Post", "Post"]
    second.refresh_from_db()
    assert second.property_bag["authors"] == [JANE]
    assert second.new_stand_ins == []


def test_a_split_name_mints_one_per_turn_and_keeps_the_order(pipeline):
    pipeline.mapping_document = _document(
        [{"value": "Mira Chen", "refs": [MIRA]}],
        split={"separators": ["and", ","]},
    )
    pipeline.save()
    ann = "0x" + "f" * 64
    run = _run(pipeline, "Jane Doe, Mira Chen and Ann Lee")
    sidecar = FeedPublish(JANE, ann, POST)
    with mock.patch(PUBLISH, sidecar):
        for _ in range(3):
            publish_run(run.pk)
    assert sidecar.models == ["Identity", "Identity", "Post"]
    assert sidecar.calls[2]["property_bag"]["authors"] == [JANE, MIRA, ann]


def test_a_run_with_no_one_to_mint_publishes_as_before(pipeline):
    run = _run(pipeline, "Mira Chen")
    sidecar = FeedPublish(POST)
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
    assert sidecar.models == ["Post"]
    assert "authors" not in sidecar.calls[0]["property_bag"]


# —— Try again lands one stand-in ——


def test_a_retry_after_an_unknown_outcome_that_landed_sends_no_second_stand_in(
    pipeline,
):
    run = _run(pipeline)
    with mock.patch(PUBLISH, FeedPublish(httpx.ReadTimeout("timed out"))):
        publish_run(run.pk)
    run.refresh_from_db()
    mint = StandInMint.objects.get()
    assert run.status == Status.FAILED
    assert "stand-in for Jane Doe" in run.error
    assert (mint.seed_uid, mint.nonce_from_block) == ("", CHAIN_BLOCK)

    _again(run)
    landed = {"outcome": "sealed", "seedUid": JANE}
    sidecar = FeedPublish(POST)
    with (
        mock.patch(LOOKUP, return_value=landed) as lookup,
        mock.patch(PUBLISH, sidecar),
    ):
        publish_run(run.pk)
        publish_run(run.pk)
    assert lookup.call_args.kwargs == {
        "managed_address": mint.nonce_sender,
        "nonce_key": f"stand-in:{mint.pk}:1",
        "from_block": CHAIN_BLOCK,
        "model_name": "Identity",
    }
    assert sidecar.models == ["Post"]
    assert sidecar.calls[0]["property_bag"]["authors"] == [JANE]
    run.refresh_from_db()
    assert run.new_stand_ins == ["Jane Doe"]


def test_a_retry_when_nothing_landed_sends_under_the_same_key(pipeline, chain_block):
    run = _run(pipeline)
    with mock.patch(PUBLISH, FeedPublish(RuntimeError("bundler down"))):
        publish_run(run.pk)
    _again(run)
    sidecar = FeedPublish(JANE)
    with (
        mock.patch(LOOKUP, return_value={"outcome": "none"}),
        mock.patch(PUBLISH, sidecar),
    ):
        publish_run(run.pk)
    mint = StandInMint.objects.get()
    assert sidecar.calls[0]["nonce_key"] == f"stand-in:{mint.pk}:1"
    assert mint.seed_uid == JANE
    assert chain_block.call_count == 1


def test_another_items_run_continues_the_same_stand_in(pipeline):
    first, second = _run(pipeline), _run(pipeline, key="item-2")
    with mock.patch(PUBLISH, FeedPublish(httpx.ReadTimeout("timed out"))):
        publish_run(first.pk)
    sidecar = FeedPublish()
    with (
        mock.patch(LOOKUP, return_value={"outcome": "sealed", "seedUid": JANE}),
        mock.patch(PUBLISH, sidecar),
    ):
        publish_run(second.pk)
    assert sidecar.calls == []
    assert StandInMint.objects.get().seed_uid == JANE
    first.refresh_from_db()
    second.refresh_from_db()
    # The run that sent it is the one that says so.
    assert (first.new_stand_ins, second.new_stand_ins) == (["Jane Doe"], [])


def test_a_chain_that_cant_be_read_sends_nothing(pipeline):
    run = _run(pipeline)
    with mock.patch(PUBLISH, FeedPublish(httpx.ReadTimeout("timed out"))):
        publish_run(run.pk)
    _again(run)
    sidecar = FeedPublish()
    with (
        mock.patch(LOOKUP, side_effect=RuntimeError("RPC down")),
        mock.patch(PUBLISH, sidecar),
    ):
        publish_run(run.pk)
    assert sidecar.calls == []
    run.refresh_from_db()
    assert run.status == Status.FAILED


def test_a_landed_revert_moves_to_the_next_key(pipeline):
    run = _run(pipeline)
    sidecar = FeedPublish({"outcome": "reverted", "transactionHash": "0x1"}, JANE)
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
    mint = StandInMint.objects.get()
    assert [call["nonce_key"] for call in sidecar.calls] == [
        f"stand-in:{mint.pk}:1",
        f"stand-in:{mint.pk}:2",
    ]
    assert mint.seed_uid == JANE


@pytest.mark.parametrize("outcome", ["needs_check", "partial"])
def test_what_cant_be_matched_waits_for_a_person(pipeline, outcome: str):
    run = _run(pipeline)
    with mock.patch(PUBLISH, FeedPublish({"outcome": outcome, "error": "Two."})):
        publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert StandInMint.objects.get().needs_check is True
    _again(run)
    sidecar = FeedPublish()
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
    assert sidecar.calls == []


def test_a_post_that_fails_after_its_stand_in_mints_nothing_again(pipeline):
    run = _run(pipeline)
    sidecar = FeedPublish(JANE, RuntimeError("bundler down"), POST)
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
        publish_run(run.pk)
        with mock.patch(LOOKUP, return_value={"outcome": "none"}):
            _again(run)
        run.property_bag["authors"] = [JANE]
        run.save()
        publish_run(run.pk)
    assert sidecar.models == ["Identity", "Post", "Post"]
    run.refresh_from_db()
    assert run.status == Status.SEALED
    assert run.new_stand_ins == ["Jane Doe"]


def test_a_stand_in_whose_entry_was_dropped_is_named_again_not_minted(pipeline):
    # A page left open saves the authors list it loaded, without the new entry.
    StandInMint.objects.create(
        pipeline=pipeline,
        kept_for=PUB_UID,
        name="Jane Doe",
        name_key="jane doe",
        seed_uid=JANE,
    )
    run = _run(pipeline)
    sidecar = FeedPublish(POST)
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
        publish_run(run.pk)
    assert sidecar.models == ["Post"]
    assert sidecar.calls[0]["property_bag"]["authors"] == [JANE]


def test_an_entry_the_owner_wrote_meanwhile_stays(pipeline):
    run = _run(pipeline)

    def publish(**_kwargs):
        pipeline.mapping_document = _document([{"value": "Jane Doe", "refs": [MIRA]}])
        pipeline.save()
        return {"outcome": "sealed", "seedUid": JANE}

    with mock.patch(PUBLISH, side_effect=publish):
        publish_run(run.pk)
    assert _entries(pipeline) == [{"value": "Jane Doe", "refs": [MIRA]}]


# —— A worker that died ——


def _strand(run: FeedItemRun) -> None:
    long_ago = timezone.now() - timedelta(hours=1)
    FeedItemRun.objects.filter(pk=run.pk).update(
        status=Status.PUBLISHING,
        queued_at=long_ago,
        publishing_at=long_ago,
        created_at=long_ago,
    )


def test_a_worker_lost_while_minting_never_says_nothing_went_out(pipeline):
    run = _run(pipeline)
    StandInMint.objects.create(
        pipeline=pipeline,
        run=run,
        kept_for=PUB_UID,
        name="Jane Doe",
        name_key="jane doe",
        nonce_from_block=CHAIN_BLOCK,
        nonce_sender="0xabc",
    )
    _strand(run)
    settle_stranded_publish(run.pk)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert run.error.startswith("PermaPress stopped while publishing a stand-in for")


def test_a_worker_lost_before_a_mint_says_nothing_went_out(pipeline):
    run = _run(pipeline)
    _strand(run)
    settle_stranded_publish(run.pk)
    run.refresh_from_db()
    assert run.error == NOTHING_SENT


# —— What holds instead ——


def test_the_sixth_new_name_in_a_day_holds(pipeline):
    for i in range(DAILY_LIMIT):
        StandInMint.objects.create(
            pipeline=pipeline,
            kept_for=PUB_UID,
            name=f"N{i}",
            name_key=f"n{i}",
            seed_uid=f"u{i}",
        )
    run = _run(pipeline)
    sidecar = FeedPublish()
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
    run.refresh_from_db()
    assert (run.status, run.held_author) == (Status.HELD, "Jane Doe")
    assert run.error == "Jane Doe is the sixth new name today."
    assert StandInMint.objects.count() == DAILY_LIMIT

    StandInMint.objects.update(created_at=timezone.now() - timedelta(days=2))
    _again(run)
    with mock.patch(PUBLISH, FeedPublish(JANE)):
        publish_run(run.pk)
    assert StandInMint.objects.filter(seed_uid=JANE).exists()


def test_a_name_that_looks_like_one_minted_while_it_waited_holds(pipeline):
    first = _run(pipeline, "J. Doe")
    second = _run(pipeline, "Jane Doe", key="item-2")
    sidecar = FeedPublish(JANE)
    with mock.patch(PUBLISH, sidecar):
        publish_run(first.pk)
        publish_run(second.pk)
    second.refresh_from_db()
    assert second.status == Status.HELD
    assert second.error == "Jane Doe looks like J. Doe. Say who wrote it."


def test_a_name_that_looks_like_one_sent_with_no_entry_yet_holds(pipeline):
    # The first send's outcome is unknown, so nothing on the list names it.
    first = _run(pipeline, "Jide Okafor")
    second = _run(pipeline, "J. Okafor", key="item-2")
    sidecar = FeedPublish(httpx.ReadTimeout("timed out"))
    with mock.patch(PUBLISH, sidecar):
        publish_run(first.pk)
        publish_run(second.pk)
    second.refresh_from_db()
    assert second.status == Status.HELD
    assert second.error == "J. Okafor looks like Jide Okafor. Say who wrote it."
    assert StandInMint.objects.count() == 1
    document = pipeline_mapping_document(pipeline)
    # The first name still has its own to go on with.
    assert item_author(pipeline, first.raw_item, document).mint == ["Jide Okafor"]
    split = {**document["mappings"][0], "split": {"separators": ["and"]}}
    authors = item_author(
        pipeline,
        {"creator": "Mira Chen and J. Okafor"},
        {**document, "mappings": [split]},
    )
    assert authors.looks_like == "Jide Okafor"


def test_leaving_the_choice_while_a_run_waits_mints_nothing(pipeline):
    run = _run(pipeline)
    pipeline.unassigned_author = "hold"
    pipeline.save()
    sidecar = FeedPublish()
    with mock.patch(PUBLISH, sidecar):
        publish_run(run.pk)
    run.refresh_from_db()
    assert sidecar.calls == []
    assert (run.status, run.held_author) == (Status.HELD, "Jane Doe")


def test_a_new_byline_choice_maps_the_run_again(pipeline):
    run = _run(pipeline)
    pipeline.unassigned_author = "as_identity"
    pipeline.unassigned_author_ref = MIRA
    pipeline.unassigned_author_name = "The Desk"
    pipeline.save()
    with (
        mock.patch(PUBLISH, FeedPublish()),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as mapped,
    ):
        publish_run(run.pk)
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    mapped.assert_called_once_with(run.pk)


# —— The flag, and Re-publish ——


def test_where_the_flag_is_off_the_choice_is_refused_and_a_stored_one_holds(
    pipeline,
    settings,
):
    assert "stand-ins" in capabilities()
    choice = {"unassignedAuthor": "as_stand_in"}
    assert parse_unassigned_author(choice)[0] == {
        "unassigned_author": "as_stand_in",
        "unassigned_author_ref": "",
        "unassigned_author_name": "",
    }
    settings.PERMAPRESS_ENV = "production"
    assert "stand-ins" not in capabilities()
    assert parse_unassigned_author(choice) == (
        None,
        "unassignedAuthor must be hold, as_identity or name_only.",
    )
    # A page sends the stored choice back with every save of anything else.
    kept, error = parse_unassigned_author(choice, pipeline.unassigned_author)
    assert error is None
    assert kept is not None
    assert kept["unassigned_author"] == "as_stand_in"
    document = pipeline_mapping_document(pipeline)
    authors = item_author(pipeline, {"creator": "Jane Doe"}, document)
    assert (authors.held, authors.mint) == (True, [])


def test_a_republish_holds_since_its_owner_signed_for_no_stand_ins(
    pipeline,
    migration,
):
    document = pipeline_mapping_document(pipeline)
    authors = item_author(pipeline, {"creator": "Jane Doe"}, document, migration)
    assert (authors.held, authors.mint) == (True, [])
