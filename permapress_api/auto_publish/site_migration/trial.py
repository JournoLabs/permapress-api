"""Run test on a Re-publish post: map it as it would publish, and seal nothing.

Approval needs at least one test since the map last changed. A test that failed
counts: the author may know that post is the odd one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.services import dry_run_raw_item
from permapress_api.auto_publish.services import missing_required
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.site_migration.extract import ExtractFailedError
from permapress_api.auto_publish.site_migration.extract import migration_raw_item
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item

if TYPE_CHECKING:
    from permapress_api.auto_publish.models import Migration
    from permapress_api.auto_publish.models import MigrationCandidate

__all__ = ["Fetcher", "test_candidate", "tested_since_map_change"]


def test_candidate(
    migration: Migration,
    candidate: MigrationCandidate,
    fetcher: Fetcher,
) -> tuple[FeedItemRun, dict[str, Any] | None, list[str]]:
    """The Tested run, its bag and the fields it would be held for.

    No When check: Inspect applied it. ``HostBusyError``, ``OverBudgetError`` and
    ``httpx.TransportError`` propagate, saving no run. The pages and files the map
    reads come out of the fetcher's budget too.
    """
    pipeline = migration.pipeline
    assert pipeline is not None
    candidate.migration = migration
    prefetched: dict[str, dict[str, Any]] | None = None
    error = ""
    try:
        raw, prefetched = migration_raw_item(candidate, fetcher)
    except ExtractFailedError as exc:
        raw = candidate_raw_item(candidate)
        error = exc.sentence
    run, bag = dry_run_raw_item(
        pipeline,
        raw,
        natural_key=candidate.canonical_url,
        migration=migration,
        prefetched=prefetched,
        fetcher=fetcher,
        error=error,
    )
    missing = (
        missing_required(bag, raw, pipeline_mapping_document(pipeline))
        if bag is not None
        else []
    )
    return run, bag, missing


def tested_since_map_change(migration: Migration) -> bool:
    """A Tested run of this Re-publish since the map last changed (any, when the
    pipeline has no change on record)."""
    runs = FeedItemRun.objects.filter(
        migration=migration,
        status=FeedItemRun.Status.TESTED,
    )
    pipeline = migration.pipeline
    if pipeline is not None and pipeline.mapping_updated_at is not None:
        runs = runs.filter(created_at__gte=pipeline.mapping_updated_at)
    return runs.exists()
