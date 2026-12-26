"""Predicate tests that do not need the Django test DB.

The tables below are what permapress's packages/app/src/helpers/feedMapWhen.ts answers
for the same items: Setup shows its answer, and the poll acts on ours. Change them
together.
"""

from typing import Any

import pytest

from permapress_api.auto_publish.publish_when import InvalidPublishWhenError
from permapress_api.auto_publish.publish_when import item_matches_when
from permapress_api.auto_publish.publish_when import parse_publish_when
from permapress_api.auto_publish.publish_when import unmet_conditions

NEWS = {"category": "News", "creator": "Mara Chen", "title": "The case for paper"}
OPINION = {"category": "Opinion", "creator": "Staff", "title": "Winter dispatch"}


def test_empty_when_matches_all() -> None:
    assert item_matches_when({}, NEWS) is True
    assert item_matches_when(None, NEWS) is True


def test_all_and_any() -> None:
    when = {
        "join": "all",
        "conditions": [
            {"field": "rss-category", "op": "is", "value": "News"},
            {"field": "rss-creator", "op": "is-not", "value": "Staff"},
        ],
    }
    staff_news = {**NEWS, "creator": "Staff"}
    mara_opinion = {**OPINION, "creator": "Mara Chen"}
    assert item_matches_when(when, NEWS) is True
    assert item_matches_when(when, staff_news) is False
    assert item_matches_when(when, mara_opinion) is False
    when["join"] = "any"
    assert item_matches_when(when, staff_news) is True
    assert item_matches_when(when, mara_opinion) is True
    assert item_matches_when(when, OPINION) is False


def _matches(op: str, value: str, item: dict[str, Any], field: str = "rss-f") -> bool:
    condition = {"field": field, "op": op, "value": value}
    return item_matches_when({"join": "all", "conditions": [condition]}, item)


@pytest.mark.parametrize(
    ("op", "value", "matching", "not_matching"),
    [
        ("is", "NEWS", "News", "News and views"),
        ("is-not", "NEWS", "News and views", "News"),
        ("contains", "PAPER", "The case for paper", "Winter dispatch"),
        ("not-contains", "PAPER", "Winter dispatch", "The case for paper"),
        ("empty", "", " \n", "x"),
        ("not-empty", "", "x", " \n"),
    ],
)
def test_each_comparison(op, value, matching, not_matching) -> None:
    assert _matches(op, value, {"f": matching}) is True
    assert _matches(op, value, {"f": not_matching}) is False


@pytest.mark.parametrize(
    ("raw", "text"),
    [
        ("News", "News"),
        ("  News ", "  News "),
        (7, "7"),
        (1.5, "1.5"),
        (True, "true"),
        (["News", "Local"], "News, Local"),
        (["News", "", None, 7], "News, 7"),
        ([{"_": "News", "$": {"domain": "x"}}, "Local"], "News, Local"),
        ({"_": "News"}, "News"),
        ({"value": "News"}, "News"),
        ({"#text": "News"}, "News"),
        ({"url": "https://a.test/x.jpg"}, "https://a.test/x.jpg"),
        ({"href": "https://a.test/x"}, "https://a.test/x"),
        ({"_": " ", "url": "https://a.test/x"}, "https://a.test/x"),
        # Shapes with no text: feed-ingest lifts an attribute's url before we see it.
        ({"$": {"url": "https://a.test/x.jpg"}}, ""),
        ({"_": 7}, ""),
        ({}, ""),
        ([], ""),
        (None, ""),
    ],
)
def test_each_value_shape(raw, text) -> None:
    item = {"f": raw}
    assert _matches("is", text, item) is True
    assert _matches("is", f"{text}?", item) is False
    assert _matches("empty", "", item) is (not text)


@pytest.mark.parametrize(
    ("field", "item", "text"),
    [
        ("rss-creator", {"creator": "Mara"}, "Mara"),
        ("creator", {"rss-creator": "Mara"}, "Mara"),
        ("rss-creator", {"rss-creator": "Mara", "creator": "Ada"}, "Mara"),
        # A key that is there answers, even with nothing in it.
        ("rss-creator", {"rss-creator": "", "creator": "Ada"}, ""),
        # Another key for the same thing isn't found.
        ("rss-creator", {"dc:creator": "Mara"}, ""),
    ],
)
def test_which_key_a_field_reads(field, item, text) -> None:
    assert _matches("is", text, item, field) is True
    assert _matches("not-empty", "", item, field) is bool(text)


def test_contains_and_empty() -> None:
    assert item_matches_when(
        {
            "join": "all",
            "conditions": [{"field": "rss-title", "op": "contains", "value": "paper"}],
        },
        NEWS,
    )
    assert item_matches_when(
        {
            "join": "all",
            "conditions": [{"field": "rss-missing", "op": "empty"}],
        },
        NEWS,
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"field": "rss-category", "op": "equals", "value": "News"},
        {"field": "rss-category", "value": "News"},
        {"field": " ", "op": "is", "value": "News"},
        {"op": "is", "value": "News"},
        "rss-category is News",
        None,
    ],
)
def test_a_malformed_condition_is_refused_not_dropped(bad) -> None:
    """The app drops one. Here that would widen what a feed publishes: with no
    condition left, every item matches."""
    good = {"field": "rss-title", "op": "contains", "value": "paper"}
    for conditions in ([bad], [good, bad]):
        when = {"join": "all", "conditions": conditions}
        with pytest.raises(InvalidPublishWhenError):
            parse_publish_when(when)
        with pytest.raises(InvalidPublishWhenError):
            item_matches_when(when, NEWS)


def test_unmet_conditions() -> None:
    when = {
        "join": "all",
        "conditions": [
            {"field": "rss-category", "op": "is", "value": "News"},
            {"field": "rss-title", "op": "contains", "value": "weekly"},
        ],
    }
    assert unmet_conditions(when, NEWS) == [1]
    assert unmet_conditions(when, OPINION) == [0, 1]
    when["join"] = "any"
    # One match is enough, so the item fails nothing.
    assert unmet_conditions(when, NEWS) == []
    assert unmet_conditions(when, OPINION) == [0, 1]
    assert unmet_conditions({}, OPINION) == []
    assert unmet_conditions(None, OPINION) == []
