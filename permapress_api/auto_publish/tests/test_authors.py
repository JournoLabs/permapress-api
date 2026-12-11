"""Authors on a mapped feed: every name, and a hold for the rest (0183-0185)."""

from __future__ import annotations

from unittest import mock

import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.authors import resolve_item_author
from permapress_api.auto_publish.derive_assemble import byline_names
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import normalize_lookup_block
from permapress_api.billing.models import Subscription

PUB_UID = "pub-seed-uid-authors-001"
WALLET = "0x0000000000000000000000000000000000000002"
MIRA = "0xidentity-mira"
STAFF = "0xidentity-staff"
TOMAS = "0xidentity-tomas"
PRIYA = "0xidentity-priya"


def _authors_edge(entries: list[dict], split: list[str] | None = None) -> dict:
    edge: dict = {
        "sourceId": "rss-creator",
        "propertyName": "authors",
        "resolve": "lookup",
        "lookup": {"entries": entries},
    }
    if split is not None:
        edge["split"] = {"separators": split}
    return edge


def _mapping(entries: list[dict], split: list[str] | None = None) -> dict:
    return {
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
            _authors_edge(entries, split),
        ],
    }


@pytest.fixture
def premium_wallet(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_authors_test",
        stripe_subscription_id="sub_authors_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


def _pipeline(wallet: str, **fields: object) -> FeedPipeline:
    defaults: dict[str, object] = {
        "publication_seed_uid": PUB_UID,
        "wallet_address": wallet,
        "feed_url": "https://example.com/rss",
        "mapping_document": _mapping([{"value": "Mira Chen", "ref": MIRA}]),
        "enabled": True,
    }
    return FeedPipeline.objects.create(**{**defaults, **fields})


def _run(pipeline: FeedPipeline, creator: str, key: str = "item-1") -> FeedItemRun:
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=key,
        item_title="The pier inquiry",
        raw_item={
            "title": "The pier inquiry",
            "creator": creator,
            "content:encoded": "<p>Body</p>",
        },
        status=FeedItemRun.Status.DETECTED,
    )


def _sidecar_bag(**extra: object):
    """The sidecar's sync apply: exact lookup match only, so it misses on case."""
    return mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        return_value={
            "title": "The pier inquiry",
            "html": "<p>Body</p>",
            **extra,
        },
    )


def _jwt(wallet: str):
    return mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=wallet,
    )


# ---- matching -------------------------------------------------------------


def test_author_key_ignores_case_spacing_and_composition() -> None:
    assert author_key("  Mira   Chen ") == author_key("mira chen")
    # é as one code point and as e + combining acute are the same name.
    assert author_key("Tomás Reyes") == author_key("Tomás REYES")
    assert author_key("J. Okafor") != author_key("Jide Okafor")


def test_a_legacy_ref_row_reads_and_saves_as_one_ref() -> None:
    entries = [{"value": "Mira Chen", "ref": MIRA}]
    resolved = resolve_item_author(
        item_name="mira chen",
        mapping_document=_mapping(entries),
        unassigned="hold",
        unassigned_ref="",
        unassigned_name="",
    )
    assert resolved.refs == [MIRA]
    assert normalize_lookup_block({"entries": entries}) == {
        "entries": [{"value": "Mira Chen", "refs": [MIRA]}],
    }


def test_a_refs_row_saves_in_order_without_empty_or_repeated_refs() -> None:
    entries = [{"value": " Mira Chen ", "refs": [TOMAS, " ", MIRA, TOMAS]}]
    assert normalize_lookup_block({"entries": entries}) == {
        "entries": [{"value": "Mira Chen", "refs": [TOMAS, MIRA]}],
    }
    assert normalize_lookup_block({"entries": [{"value": "Nobody", "refs": []}]}) == {
        "entries": [],
    }


@pytest.mark.parametrize(
    ("mode", "expected_refs", "held"),
    [
        ("hold", [], True),
        ("as_identity", [STAFF], False),
        ("name_only", [], False),
    ],
)
def test_a_name_with_no_entry_follows_the_pipeline_choice(
    mode: str,
    expected_refs: list[str],
    held: bool,  # noqa: FBT001
) -> None:
    resolution = resolve_item_author(
        item_name="Priya Shah",
        mapping_document=_mapping([{"value": "Mira Chen", "ref": MIRA}]),
        unassigned=mode,
        unassigned_ref=STAFF if mode == "as_identity" else "",
        unassigned_name="Saltline Staff" if mode == "as_identity" else "",
    )
    assert resolution.name == "Priya Shah"
    assert resolution.refs == expected_refs
    assert resolution.held is held
    assert resolution.byline == (
        "Saltline Staff" if mode == "as_identity" else "Priya Shah"
    )


def test_as_identity_with_no_identity_holds_rather_than_guess() -> None:
    resolution = resolve_item_author(
        item_name="Priya Shah",
        mapping_document=_mapping([]),
        unassigned="as_identity",
        unassigned_ref="",
        unassigned_name="",
    )
    assert resolution.held is True


def test_no_authors_map_or_no_name_leaves_the_bag_alone() -> None:
    no_map = resolve_item_author(
        item_name="Priya Shah",
        mapping_document={
            "mappings": [{"sourceId": "rss-title", "propertyName": "title"}],
        },
        unassigned="hold",
        unassigned_ref="",
        unassigned_name="",
    )
    no_name = resolve_item_author(
        item_name="  ",
        mapping_document=_mapping([]),
        unassigned="hold",
        unassigned_ref="",
        unassigned_name="",
    )
    assert no_map.refs is None
    assert no_map.held is False
    assert no_name.refs is None
    assert no_name.held is False


def test_byline_prints_the_choice_and_matches_entries_by_key() -> None:
    mappings = _mapping([{"value": "Mira Chen", "ref": MIRA}])["mappings"]
    assert byline_names({"creator": "MIRA  CHEN"}, mappings) == ["Mira Chen"]
    assert byline_names({"creator": "Priya Shah"}, mappings, "Saltline Staff") == [
        "Saltline Staff",
    ]


# ---- map_run --------------------------------------------------------------


@pytest.mark.django_db
def test_map_run_holds_a_name_nobody_assigned_before_mapping(
    premium_wallet: str,
) -> None:
    run = _run(_pipeline(premium_wallet), "Priya Shah")
    with (
        _sidecar_bag() as apply,
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.held_author == "Priya Shah"
    assert run.error == "Priya Shah isn't on the authors list."
    apply.assert_not_called()
    publish.assert_not_called()


@pytest.mark.django_db
def test_map_run_matches_an_entry_whatever_the_case(premium_wallet: str) -> None:
    run = _run(_pipeline(premium_wallet), "mira chen")
    with (
        _sidecar_bag(),
        mock.patch(
            "permapress_api.auto_publish.tasks.publish_feed_item.delay",
        ) as publish,
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["authors"] == [MIRA]
    publish.assert_called_once_with(run.id)


@pytest.mark.django_db
def test_map_run_publishes_as_the_chosen_identity(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        unassigned_author="as_identity",
        unassigned_author_ref=STAFF,
        unassigned_author_name="Saltline Staff",
    )
    run = _run(pipeline, "Priya Shah")
    with (
        _sidecar_bag(),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["authors"] == [STAFF]


@pytest.mark.django_db
def test_map_run_publishes_with_the_name_only(premium_wallet: str) -> None:
    run = _run(_pipeline(premium_wallet, unassigned_author="name_only"), "Priya Shah")
    with (
        _sidecar_bag(authors=["stale-ref"]),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert "authors" not in run.property_bag


# ---- PUT …/authors (0185) ---------------------------------------------------


@pytest.mark.django_db
def test_assigning_a_name_writes_entries_only_and_releases_nothing(
    premium_wallet: str,
) -> None:
    pipeline = _pipeline(premium_wallet)
    held = _run(pipeline, "Priya Shah", key="held-priya")
    held.status = FeedItemRun.Status.HELD
    held.held_author = "Priya Shah"
    held.save()
    other = _run(pipeline, "Hannah Lowe", key="held-hannah")
    other.status = FeedItemRun.Status.HELD
    other.held_author = "Hannah Lowe"
    other.save()
    before = pipeline.mapping_document

    with (
        _jwt(premium_wallet),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap,
    ):
        res = APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.id}/authors",
            {
                "entries": [
                    {"value": "Mira Chen", "ref": MIRA},
                    {"value": "priya  shah", "ref": "0xidentity-priya"},
                ],
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )

    assert res.status_code == status.HTTP_200_OK
    pipeline.refresh_from_db()
    assert pipeline.enabled is True
    edge = next(
        m
        for m in pipeline.mapping_document["mappings"]
        if m["propertyName"] == "authors"
    )
    assert edge["lookup"]["entries"] == [
        {"value": "Mira Chen", "refs": [MIRA]},
        {"value": "priya shah", "refs": ["0xidentity-priya"]},
    ]
    others = [
        m
        for m in pipeline.mapping_document["mappings"]
        if m["propertyName"] != "authors"
    ]
    assert others == [m for m in before["mappings"] if m["propertyName"] != "authors"]
    assert "released" not in res.json()
    # Nothing publishes because a name was assigned (0248); the author is asked.
    assert res.json()["pipeline"]["heldAuthorCount"] == 2  # noqa: PLR2004
    remap.assert_not_called()
    held.refresh_from_db()
    other.refresh_from_db()
    assert held.status == FeedItemRun.Status.HELD
    assert other.status == FeedItemRun.Status.HELD


# ---- POST …/release (0248) --------------------------------------------------


def _release(pipeline: FeedPipeline, wallet: str, held_author: str):
    with _jwt(wallet):
        return APIClient().post(
            f"/api/auto-publish/pipelines/{pipeline.id}/release",
            {"heldAuthor": held_author},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_release_tries_again_only_that_names_answered_items_oldest_first(
    premium_wallet: str,
) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document=_mapping([{"value": "Priya Shah", "ref": "0xidentity-priya"}]),
    )
    runs = []
    for key, name in [("a", "Priya Shah"), ("b", "Hannah Lowe"), ("c", "priya  shah")]:
        run = _run(pipeline, name, key=key)
        run.status = FeedItemRun.Status.HELD
        run.held_author = name
        run.save()
        runs.append(run)
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap:
        res = _release(pipeline, premium_wallet, "PRIYA SHAH")
    assert res.status_code == status.HTTP_200_OK
    assert [run["id"] for run in res.json()["runs"]] == [runs[0].id, runs[2].id]
    assert [c.args[0] for c in remap.call_args_list] == [runs[0].id, runs[2].id]
    runs[1].refresh_from_db()
    assert runs[1].status == FeedItemRun.Status.HELD


@pytest.mark.django_db
def test_release_leaves_a_name_still_unassigned_held(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    held = _run(pipeline, "Hannah Lowe")
    held.status = FeedItemRun.Status.HELD
    held.held_author = "Hannah Lowe"
    held.save()
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap:
        res = _release(pipeline, premium_wallet, "Hannah Lowe")
    assert res.json()["runs"] == []
    remap.assert_not_called()


@pytest.mark.django_db
def test_release_is_refused_while_paused(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    res = _release(pipeline, premium_wallet, "Priya Shah")
    assert res.status_code == status.HTTP_409_CONFLICT


@pytest.mark.django_db
def test_assigning_while_paused_keeps_the_item_held(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    held = _run(pipeline, "Priya Shah")
    held.status = FeedItemRun.Status.HELD
    held.held_author = "Priya Shah"
    held.save()
    with (
        _jwt(premium_wallet),
        mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap,
    ):
        res = APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.id}/authors",
            {"entries": [{"value": "Priya Shah", "ref": "0xidentity-priya"}]},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    remap.assert_not_called()
    held.refresh_from_db()
    assert held.status == FeedItemRun.Status.HELD


@pytest.mark.django_db
def test_assigning_needs_an_authors_lookup(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [{"sourceId": "rss-title", "propertyName": "title"}],
        },
    )
    with _jwt(premium_wallet):
        res = APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.id}/authors",
            {"entries": []},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "This map has no authors lookup."


# ---- the 0184 choice on the pipeline --------------------------------------


def _put(pipeline: FeedPipeline, wallet: str, **body: object):
    with _jwt(wallet):
        return APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.id}",
            {
                "feedUrl": pipeline.feed_url,
                "mappingDocument": pipeline.mapping_document,
                "enabled": pipeline.enabled,
                **body,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_the_choice_round_trips_and_an_omitted_one_is_kept(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    res = _put(
        pipeline,
        premium_wallet,
        unassignedAuthor="as_identity",
        unassignedAuthorRef=STAFF,
        unassignedAuthorName="Saltline Staff",
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["unassignedAuthor"] == "as_identity"
    assert res.json()["unassignedAuthorRef"] == STAFF
    assert res.json()["unassignedAuthorName"] == "Saltline Staff"

    res = _put(pipeline, premium_wallet)
    assert res.json()["unassignedAuthor"] == "as_identity"
    assert res.json()["unassignedAuthorRef"] == STAFF


@pytest.mark.django_db
def test_publishing_as_an_identity_needs_one(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    res = _put(pipeline, premium_wallet, unassignedAuthor="as_identity")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    res = _put(pipeline, premium_wallet, unassignedAuthor="sometimes")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_leaving_hold_releases_nothing(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet)
    held = _run(pipeline, "Priya Shah")
    held.status = FeedItemRun.Status.HELD
    held.held_author = "Priya Shah"
    held.save()
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap:
        res = _put(pipeline, premium_wallet, unassignedAuthor="name_only")
    assert res.status_code == status.HTTP_200_OK
    remap.assert_not_called()
    held.refresh_from_db()
    assert held.status == FeedItemRun.Status.HELD


# ---- joint bylines (0244) and split, then lookup (0245) ---------------------

SPLIT = ["and", "&"]
JOINT = "Mira Chen and Priya Shah"


def _resolve(
    name: str,
    entries: list[dict],
    split: list[str] | None = None,
    mode: str = "hold",
    ref: str = "",
):
    return resolve_item_author(
        item_name=name,
        mapping_document=_mapping(entries, split),
        unassigned=mode,
        unassigned_ref=ref,
        unassigned_name="Saltline Staff" if ref else "",
    )


def test_a_whole_joint_entry_names_every_ref_in_order() -> None:
    resolved = _resolve(
        "mira chen and tomás reyes",
        [{"value": "Mira Chen and Tomás Reyes", "refs": [MIRA, TOMAS]}],
    )
    assert resolved.refs == [MIRA, TOMAS]
    assert resolved.byline == "Mira Chen and Tomás Reyes"
    assert resolved.held is False


def test_a_whole_entry_beats_the_split() -> None:
    resolved = _resolve(
        "Saltline Investigations & Desk",
        [
            {"value": "Saltline Investigations & Desk", "refs": [STAFF]},
            {"value": "Saltline Investigations", "refs": [MIRA]},
            {"value": "Desk", "refs": [TOMAS]},
        ],
        SPLIT,
    )
    assert resolved.refs == [STAFF]
    assert resolved.split is False


def test_split_with_every_part_known_names_them_all_in_order() -> None:
    resolved = _resolve(
        "Priya Shah AND Mira Chen & Priya Shah",
        [{"value": "Mira Chen", "ref": MIRA}, {"value": "priya shah", "refs": [PRIYA]}],
        SPLIT,
    )
    assert resolved.refs == [PRIYA, MIRA]
    assert resolved.byline == "Priya Shah AND Mira Chen & Priya Shah"
    assert resolved.held is False


def test_and_inside_a_word_does_not_split() -> None:
    resolved = _resolve("Mira Anderson", [{"value": "Mira", "ref": MIRA}], SPLIT)
    assert resolved.split is False
    assert resolved.held is True
    assert resolved.held_sentence == "Mira Anderson isn't on the authors list."


def test_without_split_a_joint_name_is_one_name() -> None:
    resolved = _resolve(
        JOINT,
        [{"value": "Mira Chen", "ref": MIRA}, {"value": "Priya Shah", "ref": PRIYA}],
    )
    assert resolved.split is False
    assert resolved.held is True
    assert resolved.held_author == JOINT


def test_comma_splits_only_when_turned_on() -> None:
    entries = [{"value": "Chen", "ref": MIRA}, {"value": "Mira", "ref": PRIYA}]
    assert _resolve("Chen, Mira", entries, SPLIT).held is True
    assert _resolve("Chen, Mira", entries, [","]).refs == [MIRA, PRIYA]


def test_split_holds_only_for_the_unknown_part() -> None:
    resolved = _resolve(JOINT, [{"value": "Mira Chen", "ref": MIRA}], SPLIT)
    assert resolved.held is True
    assert resolved.held_author == "Priya Shah"
    assert resolved.held_sentence == (
        "Priya Shah isn't on the authors list (from “Mira Chen and Priya Shah”)."
    )


def test_split_as_identity_stands_in_for_the_missing_part_only() -> None:
    resolved = _resolve(
        "Hannah Lowe and Mira Chen and Priya Shah",
        [{"value": "Mira Chen", "ref": MIRA}],
        SPLIT,
        mode="as_identity",
        ref=STAFF,
    )
    assert resolved.held is False
    assert resolved.refs == [STAFF, MIRA]
    assert resolved.byline == "Hannah Lowe and Mira Chen and Priya Shah"


def test_split_as_identity_with_no_identity_holds() -> None:
    resolved = _resolve(
        JOINT,
        [{"value": "Mira Chen", "ref": MIRA}],
        SPLIT,
        mode="as_identity",
    )
    assert resolved.held is True
    assert resolved.held_author == "Priya Shah"


def test_split_name_only_keeps_the_known_parts() -> None:
    resolved = _resolve(
        JOINT,
        [{"value": "Mira Chen", "ref": MIRA}],
        SPLIT,
        mode="name_only",
    )
    assert resolved.held is False
    assert resolved.refs == [MIRA]
    assert resolved.byline == JOINT


@pytest.mark.django_db
def test_map_run_holds_a_split_item_on_its_unknown_part(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document=_mapping([{"value": "Mira Chen", "refs": [MIRA]}], SPLIT),
    )
    run = _run(pipeline, JOINT)
    with _sidecar_bag() as apply:
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.held_author == "Priya Shah"
    assert run.error == (
        "Priya Shah isn't on the authors list (from “Mira Chen and Priya Shah”)."
    )
    apply.assert_not_called()


@pytest.mark.django_db
def test_map_run_writes_every_part_of_a_split_item(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document=_mapping(
            [
                {"value": "Mira Chen", "refs": [MIRA]},
                {"value": "Priya Shah", "refs": [PRIYA]},
            ],
            SPLIT,
        ),
    )
    run = _run(pipeline, JOINT)
    with (
        _sidecar_bag(),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.id)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.AWAITING_SIGNER
    assert run.property_bag is not None
    assert run.property_bag["authors"] == [MIRA, PRIYA]


def _held(
    pipeline: FeedPipeline,
    creator: str,
    held_author: str,
    key: str,
) -> FeedItemRun:
    run = _run(pipeline, creator, key=key)
    run.status = FeedItemRun.Status.HELD
    run.held_author = held_author
    run.save()
    return run


@pytest.mark.django_db
def test_releasing_a_part_finds_the_items_that_split_to_it(premium_wallet: str) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document=_mapping(
            [
                {"value": "Mira Chen", "refs": [MIRA]},
                {"value": "Priya Shah", "refs": [PRIYA]},
            ],
            SPLIT,
        ),
    )
    by_part = _held(pipeline, JOINT, "Priya Shah", "a")
    # Held as a whole name before the edge split.
    by_whole = _held(pipeline, JOINT, JOINT, "b")
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap:
        res = _release(pipeline, premium_wallet, "priya shah")
    assert [run["id"] for run in res.json()["runs"]] == [by_part.id, by_whole.id]
    assert remap.call_count == 2  # noqa: PLR2004


@pytest.mark.django_db
def test_releasing_one_part_leaves_the_item_held_on_the_next(
    premium_wallet: str,
) -> None:
    pipeline = _pipeline(
        premium_wallet,
        mapping_document=_mapping([{"value": "Mira Chen", "refs": [MIRA]}], SPLIT),
    )
    run = _held(pipeline, "Mira Chen and Hannah Lowe and Priya Shah", "Mira Chen", "a")
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as remap:
        res = _release(pipeline, premium_wallet, "Mira Chen")
    assert res.json()["runs"] == []
    remap.assert_not_called()
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.HELD
    assert run.held_author == "Hannah Lowe"
    assert run.error == (
        "Hannah Lowe isn't on the authors list "
        "(from “Mira Chen and Hannah Lowe and Priya Shah”)."
    )


@pytest.mark.django_db
def test_the_entries_endpoint_writes_refs_and_leaves_split_alone(
    premium_wallet: str,
) -> None:
    pipeline = _pipeline(premium_wallet, mapping_document=_mapping([], [",", "and"]))
    with _jwt(premium_wallet):
        res = APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.id}/authors",
            {
                "entries": [
                    {
                        "value": "Mira Chen and Tomás Reyes",
                        "refs": [MIRA, "", TOMAS, MIRA],
                    },
                    {"value": "Priya Shah", "ref": PRIYA},
                    {"value": "Nobody", "refs": []},
                ],
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    pipeline.refresh_from_db()
    edge = next(
        m
        for m in pipeline.mapping_document["mappings"]
        if m["propertyName"] == "authors"
    )
    assert edge["lookup"]["entries"] == [
        {"value": "Mira Chen and Tomás Reyes", "refs": [MIRA, TOMAS]},
        {"value": "Priya Shah", "refs": [PRIYA]},
    ]
    assert edge["split"] == {"separators": [",", "and"]}


@pytest.mark.django_db
def test_the_map_save_keeps_refs_and_a_clean_split(premium_wallet: str) -> None:
    pipeline = _pipeline(premium_wallet, enabled=False)
    document = _mapping(
        [{"value": "Mira Chen and Tomás Reyes", "refs": [MIRA, TOMAS]}],
        ["&", "or", "and", "&"],
    )
    res = _put(pipeline, premium_wallet, mappingDocument=document)
    assert res.status_code == status.HTTP_200_OK
    edge = next(
        m
        for m in res.json()["mappingDocument"]["mappings"]
        if m["propertyName"] == "authors"
    )
    assert edge == {
        "sourceId": "rss-creator",
        "propertyName": "authors",
        "resolve": "lookup",
        "lookup": {
            "entries": [{"value": "Mira Chen and Tomás Reyes", "refs": [MIRA, TOMAS]}],
        },
        "split": {"separators": ["&", "and"]},
    }
    res = _put(pipeline, premium_wallet, mappingDocument=_mapping([], ["or"]))
    edge = next(
        m
        for m in res.json()["mappingDocument"]["mappings"]
        if m["propertyName"] == "authors"
    )
    assert "split" not in edge
