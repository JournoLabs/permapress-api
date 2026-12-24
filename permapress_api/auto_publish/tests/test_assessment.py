"""What would happen to one item, in the order ingest decides it."""

from __future__ import annotations

import copy
from unittest import mock

import pytest

from permapress_api.auto_publish.assessment import ItemAssessment
from permapress_api.auto_publish.assessment import assess_feed_item
from permapress_api.auto_publish.assessment import assess_item
from permapress_api.auto_publish.assessment import outcome_fields
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import map_run

pytestmark = pytest.mark.django_db

WALLET = "0x00000000000000000000000000000000000000a1"
PUB_UID = "0x" + "a2" * 32
ITEM = {
    "guid": "g1",
    "title": "The case for paper",
    "category": "News",
    "creator": "Sam Okafor",
    "content:encoded": "<p>Body</p>",
}
BAG = {
    "title": "The case for paper",
    "slug": "the-case-for-paper",
    "html": "<p>Body</p>",
    "publication": PUB_UID,
}
MAPPING = {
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
    ],
}
AUTHORS_EDGE = {
    "sourceId": "rss-creator",
    "propertyName": "authors",
    "resolve": "lookup",
    "lookup": {"entries": []},
}
NOT_LISTED = "Sam Okafor isn't on the authors list."


def without(source: dict, *keys: str) -> dict:
    return {key: value for key, value in source.items() if key not in keys}


@pytest.fixture
def pipeline(db) -> FeedPipeline:
    return FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid=PUB_UID,
        feed_url="https://example.com/rss",
        mapping_document=copy.deepcopy(MAPPING),
    )


@pytest.fixture
def pipeline_with_authors(pipeline) -> FeedPipeline:
    pipeline.mapping_document["mappings"].append(copy.deepcopy(AUTHORS_EDGE))
    pipeline.save()
    return pipeline


@pytest.fixture
def compose():
    with mock.patch(
        "permapress_api.auto_publish.services.compose_property_bag",
        side_effect=lambda *_args, **_kwargs: dict(BAG),
    ) as composed:
        yield composed


def test_publish(pipeline, compose):
    a = assess_item(pipeline, ITEM)
    assert (a.outcome, a.reason, a.field, a.bag) == ("publish", "", "", BAG)
    assert a.missing == ()
    assert not FeedItemRun.objects.exists()


def test_held_author_comes_before_a_missing_field(pipeline_with_authors, compose):
    compose.side_effect = lambda *_args, **_kwargs: without(BAG, "html")
    a = assess_item(pipeline_with_authors, without(ITEM, "content:encoded"))
    assert (a.outcome, a.field, a.held_author) == ("hold", "authors", "Sam Okafor")
    assert a.reason == NOT_LISTED
    assert a.missing == ("html",)
    assert a.bag == without(BAG, "html")


def test_held_author_stays_a_hold_when_mapping_raises(pipeline_with_authors, compose):
    compose.side_effect = ValueError("Could not extract this URL.")
    a = assess_item(pipeline_with_authors, ITEM)
    assert (a.outcome, a.field, a.bag) == ("hold", "authors", None)
    assert a.reason == NOT_LISTED
    assert a.missing == ()


def test_missing_field_is_the_one_the_sentence_names(pipeline, compose):
    # Both are empty. Title has no source to name; html's source isn't on the item.
    pipeline.mapping_document["mappings"] = pipeline.mapping_document["mappings"][1:]
    compose.side_effect = lambda *_args, **_kwargs: without(BAG, "title", "html")
    a = assess_item(pipeline, without(ITEM, "content:encoded"))
    assert a.outcome == "hold"
    assert a.reason == "Missing html: this item has no content:encoded."
    assert a.field == "html"
    assert a.missing[0] == "title"


def test_missing_with_no_source_to_name_is_the_first(pipeline, compose):
    compose.side_effect = lambda *_args, **_kwargs: without(BAG, "title", "html")
    a = assess_item(pipeline, ITEM)
    assert a.reason == "Missing title, html. Every post needs a title, slug and html."
    assert a.field == "title"


def test_mapping_error_fails(pipeline, compose):
    compose.side_effect = ValueError("Could not extract this URL.")
    a = assess_item(pipeline, ITEM)
    assert (a.outcome, a.reason) == ("fail", "Could not extract this URL.")
    assert a.bag is None


def test_a_long_mapping_error_is_cut(pipeline, compose):
    compose.side_effect = ValueError("x" * 3000)
    assert assess_item(pipeline, ITEM).reason == "x" * 2000


def test_skip_names_unmet_conditions(pipeline, compose):
    pipeline.publish_when = {
        "join": "all",
        "conditions": [
            {"field": "rss-category", "op": "is", "value": "News"},
            {"field": "rss-title", "op": "contains", "value": "Weekly"},
        ],
    }
    a = assess_feed_item(pipeline, ITEM)
    assert (a.outcome, a.unmet) == ("skip", (1,))
    compose.assert_not_called()


def test_a_feed_item_that_passes_when_is_assessed(pipeline, compose):
    assert assess_feed_item(pipeline, ITEM).outcome == "publish"


@pytest.mark.parametrize(
    ("assessment", "fields"),
    [
        (
            ItemAssessment("publish"),
            {"outcome": "publish", "reason": None, "field": None, "unmet": None},
        ),
        (
            ItemAssessment("hold", reason=NOT_LISTED, field="authors"),
            {
                "outcome": "hold",
                "reason": NOT_LISTED,
                "field": "authors",
                "unmet": None,
            },
        ),
        (
            ItemAssessment("skip", unmet=(0, 2)),
            {"outcome": "skip", "reason": None, "field": None, "unmet": [0, 2]},
        ),
    ],
)
def test_outcome_fields(assessment, fields):
    assert outcome_fields(assessment) == fields


@pytest.mark.parametrize(
    ("raw_item", "composed", "outcome"),
    [
        (without(ITEM, "creator"), BAG, "publish"),
        (ITEM, BAG, "hold"),
        ({**ITEM, "creator": "Ada Lovelace and Sam Okafor"}, BAG, "hold"),
        (without(ITEM, "content:encoded"), without(BAG, "html"), "hold"),
        (ITEM, ValueError("Could not extract this URL."), "hold"),
        (without(ITEM, "creator", "content:encoded"), without(BAG, "html"), "hold"),
        (without(ITEM, "creator"), ValueError("Could not extract this URL."), "fail"),
    ],
    ids=[
        "publish",
        "held-author",
        "held-part-of-a-split-name",
        "held-author-and-missing",
        "held-author-and-mapping-error",
        "missing",
        "mapping-error",
    ],
)
def test_same_answer_as_ingest(
    pipeline_with_authors,
    compose,
    raw_item,
    composed,
    outcome,
):
    if isinstance(composed, Exception):
        compose.side_effect = composed
    else:
        compose.side_effect = lambda *_args, **_kwargs: dict(composed)
    edge = pipeline_with_authors.mapping_document["mappings"][-1]
    edge["split"] = {"separators": ["and"]}
    edge["lookup"]["entries"] = [{"value": "Ada Lovelace", "refs": ["uid-ada"]}]
    pipeline_with_authors.save()
    a = assess_item(pipeline_with_authors, raw_item)
    run = FeedItemRun.objects.create(
        pipeline=pipeline_with_authors,
        item_key="g1",
        raw_item=raw_item,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.services.wallet_is_premium",
            return_value=True,
        ),
        mock.patch("permapress_api.auto_publish.tasks.publish_feed_item.delay"),
    ):
        map_run(run.pk)
    run.refresh_from_db()
    assert a.outcome == outcome
    by_status: dict[str, str] = {
        FeedItemRun.Status.AWAITING_SIGNER: "publish",
        FeedItemRun.Status.HELD: "hold",
        FeedItemRun.Status.FAILED: "fail",
    }
    assert by_status[run.status] == a.outcome
    assert (run.error, run.held_author) == (a.reason, a.held_author)
