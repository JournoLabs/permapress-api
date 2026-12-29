"""What would happen to one item if it arrived now: publish, hold, skip or fail.

The checks run in ingest's order (``services._map_and_queue``), so a test and a real run
give the same answer. Nothing is written and nothing is queued.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING
from typing import Any
from typing import Literal

# The module, not its names: tests replace compose_property_bag there.
from permapress_api.auto_publish import services
from permapress_api.auto_publish.publish_when import unmet_conditions
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError

if TYPE_CHECKING:
    from permapress_api.auto_publish.models import FeedPipeline
    from permapress_api.auto_publish.models import Migration
    from permapress_api.auto_publish.site_migration.fetching import Fetcher

logger = logging.getLogger(__name__)

REASON_MAX_LEN = 2000


@dataclass(frozen=True)
class ItemAssessment:
    """``reason`` is the held or failure sentence, and ``field`` the property behind a
    hold: authors, title, slug or html. ``unmet`` lists the When conditions a skipped
    item didn't meet, by index."""

    outcome: Literal["publish", "hold", "skip", "fail"]
    reason: str = ""
    field: str = ""
    held_author: str = ""
    # Names it would publish a stand-in for first (0251).
    new_stand_ins: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    unmet: tuple[int, ...] = ()
    bag: dict[str, Any] | None = None


def failed(reason: str) -> ItemAssessment:
    return ItemAssessment("fail", reason=reason[:REASON_MAX_LEN])


def assess_item(  # noqa: PLR0913
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    *,
    migration: Migration | None = None,
    prefetched: dict[str, dict[str, Any]] | None = None,
    fetcher: Fetcher | None = None,
    out_of_time: str = "",
) -> ItemAssessment:
    """Map the item and say what ingest would do with it. Doesn't check When.

    ``OverBudgetError`` propagates, since it says nothing about the item, unless
    ``out_of_time`` gives the sentence to fail the item with.
    """
    authors = None
    try:
        document = services.pipeline_mapping_document(pipeline)
        authors = services.item_author(pipeline, raw_item, document, migration)
        bag = services.compose_property_bag(
            pipeline,
            raw_item,
            migration=migration,
            prefetched=prefetched,
            fetcher=fetcher,
        )
        missing = services.missing_required(bag, raw_item, document)
    except Exception as exc:
        over_budget = isinstance(exc, OverBudgetError)
        if over_budget and not out_of_time:
            raise
        # With its cause: the sentence alone doesn't say what failed.
        logger.info(
            "dry run failed for %s",
            pipeline.publication_seed_uid,
            exc_info=True,
        )
        if authors is None or not authors.held:
            if over_budget:
                return failed(out_of_time)
            return failed(
                services.republish_error(migration, services.MAP_FAILED)
                if migration is not None
                else str(exc),
            )
        # Ingest holds on the author before it maps, so it never meets this error.
        bag, missing = None, []
    if authors.held:
        return ItemAssessment(
            "hold",
            reason=authors.held_sentence,
            field="authors",
            held_author=authors.held_author,
            missing=tuple(missing),
            bag=bag,
        )
    if missing:
        return ItemAssessment(
            "hold",
            reason=services.held_sentence(missing, raw_item, document),
            field=services.first_missing(missing, raw_item, document),
            missing=tuple(missing),
            bag=bag,
        )
    return ItemAssessment("publish", new_stand_ins=tuple(authors.mint), bag=bag)


def assess_feed_item(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    *,
    fetcher: Fetcher | None = None,
    out_of_time: str = "",
) -> ItemAssessment:
    """When first, as the poll does, then ``assess_item``."""
    unmet = unmet_conditions(pipeline.publish_when, raw_item)
    if unmet:
        return ItemAssessment("skip", unmet=tuple(unmet))
    return assess_item(
        pipeline,
        raw_item,
        fetcher=fetcher,
        out_of_time=out_of_time,
    )


def outcome_fields(a: ItemAssessment) -> dict[str, Any]:
    """The answer as the API gives it."""
    return {
        "outcome": a.outcome,
        "reason": a.reason or None,
        "field": a.field or None,
        "unmet": list(a.unmet) if a.outcome == "skip" else None,
    }
