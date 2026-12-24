"""Predicate tests that do not need the Django test DB."""

import pytest

from permapress_api.auto_publish.publish_when import InvalidPublishWhenError
from permapress_api.auto_publish.publish_when import item_matches_when
from permapress_api.auto_publish.publish_when import parse_publish_when
from permapress_api.auto_publish.publish_when import unmet_conditions

NEWS = {"category": "News", "dc:creator": "Mara Chen", "title": "The case for paper"}
OPINION = {"category": "Opinion", "dc:creator": "Mara Chen", "title": "Winter dispatch"}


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
    assert item_matches_when(when, NEWS) is True
    assert item_matches_when(when, OPINION) is False
    when["join"] = "any"
    assert item_matches_when(when, OPINION) is True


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


def test_parse_rejects_unknown_op() -> None:
    with pytest.raises(InvalidPublishWhenError):
        parse_publish_when(
            {
                "join": "all",
                "conditions": [
                    {"field": "rss-category", "op": "equals", "value": "News"},
                ],
            },
        )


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
