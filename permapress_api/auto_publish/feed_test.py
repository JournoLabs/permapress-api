"""Run test over several items, one per request.

Requests with the same testId read one copy of the feed, so the site is asked once and
the items can't move between answers.
"""

from __future__ import annotations

import json
from html import escape
from typing import TYPE_CHECKING
from typing import Any

from django.core.cache import cache

from permapress_api.auto_publish.ingest_client import fetch_feed_xml
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.services import url_from_raw_item

if TYPE_CHECKING:
    import uuid

    from permapress_api.auto_publish.models import FeedPipeline
    from permapress_api.auto_publish.site_migration.fetching import Fetcher

TTL_SECONDS = 600
ITEM_GONE = "This item isn't in the feed any more."
ITEM_OUT_OF_TIME = (
    "Run test ran out of time before it read everything this item needs. "
    "A real publish allows longer. Try again in a minute."
)
NOT_A_FEED = "This address didn't return a feed we can read."


def feed_xml_for_test(
    pipeline: FeedPipeline,
    test_id: uuid.UUID,
    fetcher: Fetcher,
) -> str:
    """The feed as this test first read it. A read that fails raises what
    ``fetch_feed_xml`` does, or ``OverBudgetError``, and keeps nothing."""
    key = f"feed-test:{pipeline.pk}:{test_id}"
    xml = cache.get(key)
    if not isinstance(xml, str):
        xml = fetcher.within_budget(
            pipeline.feed_url,
            lambda t: fetch_feed_xml(pipeline.feed_url, timeout=t),
        )
        cache.set(key, xml, TTL_SECONDS)
    return xml


def _is_key_text(value: Any) -> bool:
    """Whether the app's value can be an item's key. A guid with attributes and no text
    reaches the app as the parsed element's JSON, and ingest passes over it."""
    if not isinstance(value, str) or not value.strip():
        return False
    if not value.lstrip().startswith("{"):
        return True
    try:
        return not isinstance(json.loads(value), dict)
    except ValueError:
        return True


def find_item(
    items: list[dict[str, Any]],
    wanted: dict[str, Any] | None,
    index: int,
) -> dict[str, Any] | None:
    """The item with ingest's key for ``wanted`` (its guid, id or link), or None.

    ``index`` picks between items that share the key, and is the only guide when
    ``wanted`` has none of the three.
    """
    at_index = items[index] if 0 <= index < len(items) else None
    names = {
        name: value
        for name in ("guid", "id", "link")
        if _is_key_text(value := (wanted or {}).get(name))
    }
    if not names:
        return at_index
    key = item_key_for(names)
    if at_index is not None and item_key_for(at_index) == key:
        return at_index
    return next((item for item in items if item_key_for(item) == key), None)


def bag_with_file_addresses(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    bag: dict[str, Any],
) -> dict[str, Any]:
    """A copy of the bag with each fetched file's address in place of its bytes, in an
    assembled html too: its feature image can be the bag's."""
    out = dict(bag)
    for edge in pipeline_mapping_document(pipeline).get("mappings") or []:
        name, source_id = edge.get("propertyName"), edge.get("sourceId")
        if edge.get("resolve") != "file" or name not in out or not source_id:
            continue
        address = url_from_raw_item(raw_item, source_id)
        if not address:
            continue
        stored, html = out[name], out.get("html")
        out[name] = address
        if (
            isinstance(stored, str)
            and stored.startswith("data:")
            and isinstance(html, str)
        ):
            out["html"] = html.replace(stored, escape(address))
    return out
