"""A Re-publish post's body, read at its turn through the host's turn.

The candidate's own ``url`` is read, not its canonical, which may drop a slash the
site needs. A page that is gone (404, 410) is read again at the address of each
candidate Inspect found to duplicate it.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING
from typing import Any

from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item
from permapress_api.auto_publish.site_migration.inspect import unreadable_reason
from permapress_api.auto_publish.site_migration.urls import site_label

if TYPE_CHECKING:
    from permapress_api.auto_publish.models import MigrationCandidate
    from permapress_api.auto_publish.site_migration.fetching import Fetched
    from permapress_api.auto_publish.site_migration.fetching import Fetcher

GONE = frozenset({404, 410})


class ExtractFailedError(Exception):
    """The post couldn't be read; ``sentence`` is the run's error."""

    def __init__(self, status: int, sentence: str) -> None:
        super().__init__(sentence)
        self.status = status
        self.sentence = sentence


def _addresses(candidate: MigrationCandidate) -> list[str]:
    others = (
        candidate.migration.candidates.filter(duplicate_of_candidate=candidate)
        .order_by("pk")
        .values_list("url", flat=True)
    )
    return [candidate.url, *[u for u in others if u != candidate.url]]


def extract_candidate(
    candidate: MigrationCandidate,
    fetcher: Fetcher,
) -> tuple[dict[str, Any], str, int]:
    """The extract body, the URL that answered and the elapsed ms.

    Raises ``ExtractFailedError``; ``HostBusyError`` propagates.
    """
    site = site_label(candidate.migration.scope)
    started = time.monotonic()
    got: Fetched | None = None
    for url in _addresses(candidate):
        got = fetcher.extract(url)
        if got.status not in GONE:
            break
    assert got is not None
    elapsed = int((time.monotonic() - started) * 1000)
    if not got.ok or got.page is None:
        raise ExtractFailedError(got.status, unreadable_reason(got.status, site))
    html = got.page.get("html")
    if not isinstance(html, str) or not html.strip():
        raise ExtractFailedError(
            got.status,
            f"PermaPress couldn't find the post's text on {site}.",
        )
    return got.page, got.url, elapsed


def migration_raw_item(
    candidate: MigrationCandidate,
    fetcher: Fetcher,
) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    """The candidate as a feed item with ``content:encoded``, and the extract body
    keyed by every address it answers to, so a map's link-extract edge reuses it."""
    page, answered, elapsed = extract_candidate(candidate, fetcher)
    raw = candidate_raw_item(candidate)
    raw["content:encoded"] = page["html"]
    prefetched = {candidate.url: page, answered: page}
    final = page.get("finalUrl")
    if isinstance(final, str) and final:
        prefetched[final] = page
    candidate.extracted_ms = elapsed
    candidate.save(update_fields=["extracted_ms"])
    return raw, prefetched
