from __future__ import annotations

import hashlib
import json
import logging
import re
import uuid
from datetime import datetime
from datetime import timedelta
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError
from django.db import transaction
from django.db.models import F
from django.db.models import Max
from django.db.models import Q
from django.utils import dateformat
from django.utils import timezone

from permapress_api.auto_publish import constants
from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.anchors import mark_pending
from permapress_api.auto_publish.authors import UNASSIGNED_AS_STAND_IN
from permapress_api.auto_publish.authors import UNASSIGNED_CHOICES
from permapress_api.auto_publish.authors import UNASSIGNED_HOLD
from permapress_api.auto_publish.authors import AuthorResolution
from permapress_api.auto_publish.authors import apply_author_resolution
from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.authors import authors_mapping
from permapress_api.auto_publish.authors import entry_refs
from permapress_api.auto_publish.authors import normalize_split_block
from permapress_api.auto_publish.authors import resolve_item_author
from permapress_api.auto_publish.authors import with_author_entries
from permapress_api.auto_publish.constants import OFF_PREMIUM_ENDED
from permapress_api.auto_publish.constants import POST_FEED_MAP_TARGETS
from permapress_api.auto_publish.constants import REQUIRED_POST_TARGETS
from permapress_api.auto_publish.derive_assemble import apply_derive_assemble
from permapress_api.auto_publish.derive_assemble import source_value
from permapress_api.auto_publish.derive_assemble import with_item_date
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.grants import session_key_for_publish
from permapress_api.auto_publish.ingest_client import apply_mapping
from permapress_api.auto_publish.ingest_client import classify_url
from permapress_api.auto_publish.ingest_client import extract_article
from permapress_api.auto_publish.ingest_client import fetch_feed_xml
from permapress_api.auto_publish.ingest_client import fetch_remote_file
from permapress_api.auto_publish.ingest_client import parse_feed_xml
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.publish_client import lookup_nonce_key
from permapress_api.auto_publish.publish_client import publish_property_bag
from permapress_api.auto_publish.publish_client import read_block
from permapress_api.auto_publish.publish_when import empty_publish_when
from permapress_api.auto_publish.publish_when import item_matches_when
from permapress_api.auto_publish.publish_when import parse_publish_when
from permapress_api.auto_publish.run_claims import claim_mapping
from permapress_api.auto_publish.run_claims import claim_publish
from permapress_api.auto_publish.run_claims import claim_settle
from permapress_api.auto_publish.run_claims import moved_recently
from permapress_api.auto_publish.run_sweep import MAY_HAVE_GONE
from permapress_api.auto_publish.run_sweep import NOTHING_SENT
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.billing.entitlement import subscription_has_ended
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.features import feature_on
from permapress_api.features import feature_served

if TYPE_CHECKING:
    from collections.abc import Callable

    from permapress_api.auto_publish.assessment import ItemAssessment
    from permapress_api.auto_publish.run_claims import Claim
    from permapress_api.auto_publish.site_migration.fetching import Fetcher

logger = logging.getLogger(__name__)

PREMIUM_ENDED_NAMED_MAX = 5
PREMIUM_ENDED_NAMED_WHEN_MORE = 3
LEGACY_RESOLVE_SOURCE_RE = re.compile(r"^resolve:(.+):(extract|file)$")
ITEM_KEY_MAX_LEN = 512
STAND_INS_FLAG = "stand-ins"


def normalize_lookup_block(raw: Any) -> dict[str, Any]:
    """Keep opaque value → refs assignments (mapping 0.7.13). Empty entries are valid.

    Rows are stored as `{value, refs}`, refs in byline order (0244); a legacy
    `{value, ref}` is stored as one ref (see `entry_refs`). A row naming no ref
    is dropped.
    """
    entries: list[dict[str, Any]] = []
    if isinstance(raw, dict) and isinstance(raw.get("entries"), list):
        for item in raw["entries"]:
            if not isinstance(item, dict):
                continue
            value = item.get("value")
            refs = entry_refs(item)
            if not isinstance(value, str) or not refs:
                continue
            trimmed_value = value.strip()
            if trimmed_value:
                entries.append({"value": trimmed_value, "refs": refs})
    return {"entries": entries}


ASSEMBLE_BLOCK_IDS = frozenset({"headline", "dek", "byline", "feature", "body"})
ALLOWED_RESOLVE = frozenset({"extract", "file", "lookup", "derive", "assemble"})


def normalize_derive_block(raw: Any) -> dict[str, Any] | None:
    """Host-owned derive spec (0125 / 0126). Only `from` + optional `fallback`."""
    if not isinstance(raw, dict):
        return None
    from_prop = raw.get("from")
    if not isinstance(from_prop, str):
        return None
    trimmed = from_prop.strip()
    if not trimmed:
        return None
    cleaned: dict[str, Any] = {"from": trimmed}
    if raw.get("fallback") is True:
        cleaned["fallback"] = True
    return cleaned


def normalize_assemble_block(raw: Any) -> dict[str, Any] | None:
    """Host-owned assemble blocks (0125 / 0127). Always includes body."""
    if not isinstance(raw, dict):
        return None
    blocks_raw = raw.get("blocks")
    if not isinstance(blocks_raw, list):
        return None
    blocks: list[str] = []
    seen: set[str] = set()
    for item in blocks_raw:
        if not isinstance(item, str) or item not in ASSEMBLE_BLOCK_IDS or item in seen:
            continue
        seen.add(item)
        blocks.append(item)
    if "body" not in seen:
        blocks.append("body")
    return {"blocks": blocks}


def normalize_mapping_entry(entry: dict[str, Any]) -> dict[str, Any] | None:  # noqa: C901, PLR0912
    """Normalize one mapping edge (0114 lookup + 0125 derive/assemble)."""
    property_name = entry.get("propertyName")
    if not isinstance(property_name, str) or not property_name.strip():
        return None

    source_id = entry.get("sourceId")
    if source_id is not None and not isinstance(source_id, str):
        return None
    if isinstance(source_id, str) and not source_id.strip():
        source_id = None

    resolve = entry.get("resolve")
    if resolve is not None and resolve not in ALLOWED_RESOLVE:
        return None

    derive = normalize_derive_block(entry.get("derive"))
    assemble = normalize_assemble_block(entry.get("assemble"))

    # Derive-only slug: no sourceId, resolve derive (0126).
    if source_id is None:
        if resolve == "derive" or (resolve is None and derive is not None):
            cleaned: dict[str, Any] = {
                "propertyName": property_name,
                "resolve": "derive",
                "derive": derive or {"from": "title", "fallback": True},
            }
            return cleaned
        return None

    legacy = LEGACY_RESOLVE_SOURCE_RE.match(source_id)
    if legacy:
        source_id = legacy.group(1)
        resolve = legacy.group(2)

    cleaned = {
        "sourceId": source_id,
        "propertyName": property_name,
    }
    if resolve in ("extract", "file", "lookup", "derive", "assemble"):
        cleaned["resolve"] = resolve
    if resolve == "lookup":
        cleaned["lookup"] = normalize_lookup_block(entry.get("lookup"))
        # Split, then lookup (0245); absent means whole values only.
        split = normalize_split_block(entry.get("split"))
        if split is not None:
            cleaned["split"] = split
    if derive is not None:
        cleaned["derive"] = derive
    if resolve == "assemble":
        cleaned["assemble"] = assemble or {"blocks": ["body"]}
    elif assemble is not None:
        cleaned["assemble"] = assemble
    return cleaned


def normalize_mapping_document(doc: dict[str, Any]) -> dict[str, Any]:
    mappings = doc.get("mappings")
    if not isinstance(mappings, list):
        return doc
    cleaned: list[dict[str, Any]] = []
    for entry in mappings:
        if not isinstance(entry, dict):
            continue
        norm = normalize_mapping_entry(entry)
        if norm is not None:
            cleaned.append(norm)
    return {**doc, "mappings": cleaned}


def _without_lookup_entries(doc: Any) -> Any:
    if not isinstance(doc, dict):
        return doc
    doc = normalize_mapping_document(doc)
    mappings = doc.get("mappings")
    if not isinstance(mappings, list):
        return doc
    out = [
        {**edge, "lookup": {**edge["lookup"], "entries": None}}
        if isinstance(edge, dict) and isinstance(edge.get("lookup"), dict)
        else edge
        for edge in mappings
    ]
    return {**doc, "mappings": out}


def mapping_changed(before: Any, after: Any) -> bool:
    """Whether a save changes the map. The authors entries alone are not a map edit
    (0185): Assign writes them on a running feed and a running Re-publish."""
    return _without_lookup_entries(before) != _without_lookup_entries(after)


def validate_mapping_document(raw: Any) -> dict[str, Any] | None:  # noqa: PLR0911
    if not isinstance(raw, dict):
        return None
    if raw.get("version") != 1:
        return None
    if raw.get("sourceKind") not in ("markdown", "rss", "xml"):
        return None
    mappings = raw.get("mappings")
    if not isinstance(mappings, list):
        return None
    cleaned: list[dict[str, Any]] = []
    for entry in mappings:
        if not isinstance(entry, dict):
            return None
        norm = normalize_mapping_entry(entry)
        if norm is None:
            return None
        cleaned.append(norm)
    return {
        "version": 1,
        "sourceKind": raw["sourceKind"],
        "mappings": cleaned,
    }


def item_key_for(item: dict[str, Any]) -> str:
    for key in ("guid", "id", "link"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()[:512]
        if isinstance(val, dict):
            inner = val.get("_") or val.get("value") or val.get("#text")
            if isinstance(inner, str) and inner.strip():
                return inner.strip()[:512]
    blob = repr(sorted(item.items()))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def item_title_for(item: dict[str, Any]) -> str:
    title = item.get("title")
    if isinstance(title, str):
        return title.strip()[:512]
    return ""


POLL_TASK_NAME = "poll-all-feed-pipelines"


def poll_interval_minutes() -> int | None:
    """
    How often beat polls, read from the schedule itself so the page only states
    what is configured (principle 3). None when polling isn't scheduled.
    """
    from django_celery_beat.models import IntervalSchedule  # noqa: PLC0415
    from django_celery_beat.models import PeriodicTask  # noqa: PLC0415

    task = (
        PeriodicTask.objects.filter(name=POLL_TASK_NAME, enabled=True)
        .select_related("interval")
        .first()
    )
    if task is None or task.interval is None:
        return None
    seconds = {
        IntervalSchedule.SECONDS: 1,
        IntervalSchedule.MINUTES: 60,
        IntervalSchedule.HOURS: 3600,
        IntervalSchedule.DAYS: 86400,
    }.get(task.interval.period)
    if seconds is None:
        return None
    return max(1, round(task.interval.every * seconds / 60))


def poll_spread_seconds() -> int:
    """
    How far apart beat spreads one cycle's feed polls: 90% of the interval, so the
    last finishes before the next cycle. 0 when polling isn't scheduled.
    """
    minutes = poll_interval_minutes()
    return int(minutes * 60 * 0.9) if minutes else 0


def _support_changed_at(pipeline: FeedPipeline) -> str | None:
    last = (
        FeedPipelineChange.objects.filter(
            pipeline=pipeline,
            actor=FeedPipelineChange.Actor.SUPPORT,
        )
        .aggregate(at=Max("created_at"))
        .get("at")
    )
    return last.isoformat() if last else None


def _republish_on(pipeline: FeedPipeline) -> dict[str, Any] | None:
    """The newest Re-publish on the pipeline that isn't finished, so the list can say
    why a pipeline that is off is there."""
    m = (
        Migration.objects.filter(pipeline=pipeline)
        .unfinished()
        .order_by("-created_at", "-pk")
        .first()
    )
    if m is None:
        return None
    return {"id": m.pk, "status": m.status, "pausedReason": m.paused_reason or None}


def pipeline_to_dict(pipeline: FeedPipeline) -> dict[str, Any]:
    mapping_document = pipeline.mapping_document
    if isinstance(mapping_document, dict):
        mapping_document = normalize_mapping_document(mapping_document)
    return {
        "id": pipeline.id,
        "publicationSeedUid": pipeline.publication_seed_uid,
        "publicationName": pipeline.publication_name or None,
        # Null for a Re-publish's pipeline on a site with no feed.
        "feedUrl": pipeline.feed_url or None,
        "mappingDocument": mapping_document,
        "publishWhen": parse_publish_when(pipeline.publish_when)
        if pipeline.publish_when
        else empty_publish_when(),
        "enabled": pipeline.enabled,
        # Set when the server turned it off (0222: "premium_ended"); null otherwise.
        "offReason": pipeline.off_reason or None,
        "turnedOffAt": (
            pipeline.turned_off_at.isoformat() if pipeline.turned_off_at else None
        ),
        "connectedAt": (
            pipeline.connected_at.isoformat() if pipeline.connected_at else None
        ),
        "lastPolledAt": (
            pipeline.last_polled_at.isoformat() if pipeline.last_polled_at else None
        ),
        "lastError": pipeline.last_error or None,
        # When PermaPress support last changed it (0219), for the owner's page.
        "supportChangedAt": _support_changed_at(pipeline),
        "unassignedAuthor": pipeline.unassigned_author or UNASSIGNED_HOLD,
        "unassignedAuthorRef": pipeline.unassigned_author_ref or None,
        "unassignedAuthorName": pipeline.unassigned_author_name or None,
        # Runs waiting for the author to say who wrote them: a count of what waits
        # on you, the one kind of count 0138 allows.
        "heldAuthorCount": FeedItemRun.objects.filter(
            pipeline=pipeline,
            status=FeedItemRun.Status.HELD,
        )
        .exclude(held_author="")
        .count(),
        "link": feed_links.pipeline_link(pipeline),
        "pollIntervalMinutes": poll_interval_minutes(),
        "checkCooldownSeconds": check_cooldown_seconds(),
        # When an item changes in the feed (0269): publish, ask or leave.
        "onItemChange": pipeline.on_item_change,
        # Changes waiting for the owner, and updates published (0269's Items tab).
        "heldUpdateCount": FeedItemUpdate.objects.filter(
            run__pipeline=pipeline,
            status=FeedItemUpdate.Status.HELD,
        ).count(),
        "updatedCount": FeedItemUpdate.objects.filter(
            run__pipeline=pipeline,
            status=FeedItemUpdate.Status.SEALED,
        ).count(),
        "republish": _republish_on(pipeline),
    }


def run_to_dict(run: FeedItemRun) -> dict[str, Any]:
    return {
        "id": run.id,
        "itemKey": run.item_key,
        "itemTitle": run.item_title,
        "status": run.status,
        "error": run.error or None,
        "seedUid": run.seed_uid or None,
        "heldAuthor": run.held_author or None,
        "newStandIns": run.new_stand_ins,
        "createdAt": run.created_at.isoformat(),
        "queuedAt": run.queued_at.isoformat() if run.queued_at else None,
        "publishingAt": run.publishing_at.isoformat() if run.publishing_at else None,
        "needsCheck": run.needs_check,
        "updateCount": run.updates.filter(status=FeedItemUpdate.Status.SEALED).count(),
        "migrationId": run.migration_id,
    }


def _scalar_str(value: Any) -> str | None:
    if isinstance(value, str) and value.strip():
        return value.strip()
    if isinstance(value, dict):
        for key in ("_", "value", "#text", "url", "href"):
            inner = value.get(key)
            if isinstance(inner, str) and inner.strip():
                return inner.strip()
        attrs = value.get("$")
        if isinstance(attrs, dict):
            for key in ("url", "href"):
                inner = attrs.get(key)
                if isinstance(inner, str) and inner.strip():
                    return inner.strip()
    return None


def _looks_like_http_url(value: str) -> bool:
    return value.lower().startswith(("http://", "https://"))


def _rss_field_key(rss_source_id: str) -> str:
    """`rss-link` → `link`; `rss-content:encoded` → `content:encoded`."""
    if rss_source_id.startswith("rss-"):
        return rss_source_id[4:]
    return rss_source_id


def url_from_raw_item(raw_item: dict[str, Any], rss_source_id: str) -> str | None:
    key = _rss_field_key(rss_source_id)
    # Newer adapters use rss-enclosure-0 — strip trailing index.
    base_key = re.sub(r"-\d+$", "", key)
    candidates = [key, base_key]
    if base_key == "mediaContent":
        candidates.append("media:content")
    if base_key == "mediaThumbnail":
        candidates.append("media:thumbnail")
    if key.startswith("enclosure"):
        candidates.extend(["enclosure", "enclosures"])

    for cand_key in candidates:
        text = _scalar_str(raw_item.get(cand_key))
        if text and _looks_like_http_url(text):
            return text
        # Array of media entries
        raw = raw_item.get(cand_key)
        if isinstance(raw, list) and raw:
            text = _scalar_str(raw[0])
            if text and _looks_like_http_url(text):
                return text
    return None


def _bag_field_empty(bag: dict[str, Any], key: str) -> bool:
    val = bag.get(key)
    if val is None:
        return True
    if isinstance(val, str):
        return not val.strip()
    return False


def _file_to_data_url(content_type: str, b64: str) -> str:
    ct = content_type.split(";", maxsplit=1)[0].strip() or "application/octet-stream"
    return f"data:{ct};base64,{b64}"


def _a_file(media_class: str) -> str:
    """`image` → `an image file`; `audio` → `an audio file`."""
    article = "an" if media_class[:1] in "aeiou" else "a"
    return f"{article} {media_class} file"


def _map_read(
    fetcher: Fetcher | None,
    url: str,
    read: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """A read a resolve job makes: at its own limit, or what a Run test has left."""
    if fetcher is None:
        return read(url)
    return fetcher.within_budget(url, lambda t: read(url, timeout=t))


def apply_resolve_mappings(  # noqa: C901, PLR0912, PLR0915
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
    prefetched: dict[str, dict[str, Any]] | None = None,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """
    Apply FieldMapping.resolve extract|file edges (0114).
    Lookup edges are applied by the ingest sidecar (mapping 0.7 sync apply).
    Raises ValueError with a run sentence on failure / type mismatch.

    `prefetched` maps a page URL to an extract body already read (a Re-publish post,
    read at its turn): an extract edge on that URL uses it instead of fetching again.

    The reads come out of the budget of `fetcher`, when given, and raise
    OverBudgetError past it.
    """
    doc = normalize_mapping_document(mapping_document)
    mappings = doc.get("mappings")
    if not isinstance(mappings, list):
        return bag

    target_names = {t["name"] for t in POST_FEED_MAP_TARGETS}

    for entry in mappings:
        if not isinstance(entry, dict):
            continue
        source_id = entry.get("sourceId")
        property_name = entry.get("propertyName")
        job = entry.get("resolve")
        if not isinstance(source_id, str) or not isinstance(property_name, str):
            continue
        if job not in ("extract", "file"):
            continue
        if property_name not in target_names:
            msg = f"Resolve target {property_name} is not on the Post model yet."
            raise ValueError(msg)

        rss_source_id = source_id
        page_url = url_from_raw_item(raw_item, rss_source_id)
        if not page_url:
            # This item has no URL here (e.g. no enclosure): the property stays
            # empty, like any unmapped value. missing_required holds the run if
            # the property is required; an optional one publishes without it.
            continue

        if _bag_field_empty(bag, "importUrl"):
            bag["importUrl"] = page_url

        if job == "extract":
            if property_name != "html":
                msg = "Extract resolve only maps onto html."
                raise ValueError(msg)
            ready = (prefetched or {}).get(page_url)
            if ready is not None and isinstance(ready.get("html"), str):
                bag["html"] = ready["html"]
                continue
            try:
                classified = _map_read(fetcher, page_url, classify_url)
            except OverBudgetError:
                raise
            except Exception as exc:
                logger.info("classify failed for %s: %s", page_url, exc)
                msg = "Could not extract this URL."
                raise ValueError(msg) from exc
            media_class = classified.get("class")
            if media_class != "html":
                if media_class in ("image", "audio", "video"):
                    msg = f"This URL is a {media_class} file, not a page."
                else:
                    msg = "Could not extract this URL."
                raise ValueError(msg)
            try:
                extracted = _map_read(fetcher, page_url, extract_article)
            except OverBudgetError:
                raise
            except Exception as exc:
                msg = "Could not extract this URL."
                raise ValueError(msg) from exc
            html = extracted.get("html")
            if not isinstance(html, str) or not html.strip():
                msg = "Could not extract this URL."
                raise ValueError(msg)
            bag["html"] = html
            continue

        # File resolve
        try:
            classified = _map_read(fetcher, page_url, classify_url)
        except OverBudgetError:
            raise
        except Exception as exc:
            logger.info("classify failed for %s: %s", page_url, exc)
            msg = "Could not fetch this file."
            raise ValueError(msg) from exc
        media_class = classified.get("class")
        expected = {
            "featureImage": "image",
            "audio": "audio",
            "video": "video",
        }.get(property_name)
        if expected is None:
            msg = f"File resolve cannot map onto {property_name}."
            raise ValueError(msg)
        if media_class == "html":
            msg = f"This URL is a page, not {_a_file(expected)}."
            raise ValueError(msg)
        if media_class != expected:
            if media_class in ("image", "audio", "video"):
                msg = f"This URL is {_a_file(media_class)}, not {_a_file(expected)}."
                raise ValueError(msg)
            # Unknown: the probe failed (host refused, timeout, upstream error) or
            # the content type says nothing. Neither means the URL is a page.
            logger.info(
                "classify gave no class for %s: %s",
                page_url,
                classified.get("error") or classified.get("contentType"),
            )
            msg = (
                "Could not fetch this file."
                if classified.get("error")
                else "Could not tell what this URL is."
            )
            raise ValueError(msg)

        try:
            fetched = _map_read(fetcher, page_url, fetch_remote_file)
        except OverBudgetError:
            raise
        except Exception as exc:
            msg = "Could not fetch this file."
            raise ValueError(msg) from exc
        b64 = fetched.get("base64")
        content_type = fetched.get("contentType")
        if not isinstance(b64, str) or not isinstance(content_type, str):
            msg = "Could not fetch this file."
            raise TypeError(msg)
        bag[property_name] = _file_to_data_url(content_type, b64)

    return bag


def feed_label(pipeline: FeedPipeline) -> str:
    """How an email names a pipeline: publication · feed host and path (0222)."""
    parts = urlsplit(pipeline.feed_url)
    where = (parts.netloc + parts.path).rstrip("/") or pipeline.feed_url
    name = pipeline.publication_name.strip()
    return f"{name} · {where}" if name else where


def turn_off_for_ended_subscription(wallet: str) -> list[int]:
    """
    Premium ended (0222): turn off every pipeline this wallet has on, on this
    chain, and email the owner which. Returns the ids this call turned off. Each
    is claimed with a conditional update, so when the webhook and a poll race,
    only one of them counts a pipeline and the email goes out once.
    """
    from permapress_api.auto_publish.site_migration.control import pause  # noqa: PLC0415

    wallet = wallet.lower()
    now = timezone.now()
    with transaction.atomic():
        candidates = list(
            FeedPipeline.objects.on_this_chain()
            .filter(wallet_address=wallet, enabled=True)
            .values_list("pk", flat=True),
        )
        turned_off = [
            pk
            for pk in candidates
            if FeedPipeline.objects.filter(pk=pk, enabled=True).update(
                enabled=False,
                off_reason=OFF_PREMIUM_ENDED,
                turned_off_at=now,
            )
        ]
        # Its running Re-publishes pause, each claimed the same way, so it's named once.
        paused = [
            m.pk
            for m in Migration.objects.on_this_chain()
            .filter(wallet_address=wallet, status=Migration.Status.RUNNING)
            .order_by("pk")
            if pause(m, Migration.PausedReason.PREMIUM_ENDED)
        ]
        if turned_off or paused:
            logger.info(
                "Premium ended for %s: %d pipeline(s) off, %d Re-publish(es) paused",
                wallet,
                len(turned_off),
                len(paused),
            )
            from permapress_api.auto_publish.tasks import send_premium_ended_email  # noqa: PLC0415

            kwargs: dict[str, Any] = {"wallet": wallet, "pipeline_ids": turned_off}
            if paused:
                kwargs["migration_ids"] = paused
            transaction.on_commit(lambda: send_premium_ended_email.delay(**kwargs))
    return turned_off


def premium_ended_email_context(
    pipeline_ids: list[int],
    migration_ids: list[int] | None = None,
) -> dict[str, Any]:
    """
    Five or fewer feeds are all named. Six or more: the three with the newest
    runs, then "And {n - 3} more" (0222). Paused Re-publishes follow, each named.
    """
    from permapress_api.auto_publish.site_migration.urls import site_label  # noqa: PLC0415

    republishes = [
        f"Re-publish from {site_label(m.scope)}"
        for m in Migration.objects.filter(pk__in=migration_ids or []).order_by("pk")
    ]
    pipelines = list(
        FeedPipeline.objects.filter(pk__in=pipeline_ids)
        .annotate(latest_run=Max("runs__created_at"))
        .order_by(F("latest_run").desc(nulls_last=True), "pk"),
    )
    count = len(pipelines)
    named = (
        pipelines
        if count <= PREMIUM_ENDED_NAMED_MAX
        else pipelines[:PREMIUM_ENDED_NAMED_WHEN_MORE]
    )
    ended_at = max(
        (p.turned_off_at for p in pipelines if p.turned_off_at),
        default=timezone.now(),
    )
    phrases = []
    if count:
        phrases.append(f"{count} Auto-publish {'feed' if count == 1 else 'feeds'}")
    if republishes:
        n = len(republishes)
        phrases.append(f"{n} {'Re-publish' if n == 1 else 'Re-publishes'}")
    return {
        "ended_on": dateformat.format(ended_at, "j M Y"),
        "count_phrase": " and ".join(phrases),
        "feeds": [feed_label(p) for p in named],
        "more_count": count - len(named),
        "republishes": republishes,
        "auto_publish_url": f"{settings.AUTH_DOMAIN.rstrip('/')}/auto-publish",
    }


def _skip_without_premium(pipeline: FeedPipeline) -> bool:
    """
    True when the owner isn't Premium. Ended: turn it off, in case the Stripe
    webhook was missed (0222). past_due: Stripe is still retrying, so skip and
    catch up if it pays.
    """
    if wallet_is_premium(pipeline.wallet_address):
        return False
    if subscription_has_ended(pipeline.wallet_address):
        turn_off_for_ended_subscription(pipeline.wallet_address)
        return True
    pipeline.last_error = "Premium lapsed; polling skipped"
    pipeline.save(update_fields=["last_error"])
    return True


def _note_poll(pipeline: FeedPipeline, error: str) -> None:
    """`update`, not `save`: the pipeline may be deleted during the poll (0158)."""
    pipeline.last_polled_at = timezone.now()
    pipeline.last_error = error
    FeedPipeline.objects.filter(pk=pipeline.pk).update(
        last_polled_at=pipeline.last_polled_at,
        last_error=error,
    )


def queue_mapping(run: FeedItemRun) -> None:
    """Send the run to a worker once it is committed.

    Requests run in one transaction. A worker that got the message sooner would read
    the run as it was, claim nothing and use the message up. A message the broker
    doesn't take is logged, and the sweep sends another.
    """
    from permapress_api.auto_publish.tasks import map_feed_item  # noqa: PLC0415

    run_id = run.pk
    transaction.on_commit(lambda: map_feed_item.delay(run_id), robust=True)


def poll_pipeline(pipeline: FeedPipeline) -> int:
    """Fetch feed, enqueue new items. Returns number of new runs created."""
    if not pipeline.enabled:
        return 0
    if _skip_without_premium(pipeline):
        return 0

    from permapress_api.auto_publish.site_migration.ticker import held_by_republish  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.ticker import migrated_urls  # noqa: PLC0415

    created = 0
    baseline = set(pipeline.baseline_item_keys or [])
    in_feed: list[tuple[str, dict[str, Any]]] = []
    try:
        xml = fetch_feed_xml(pipeline.feed_url)
        items = parse_feed_xml(xml)
        # A post a Re-publish run holds is left to that run (either side, once).
        migrated = migrated_urls(pipeline)
        for item in items:
            if not isinstance(item, dict):
                continue
            key = item_key_for(item)
            # Every item, When or not: an update applies to what was published (0269).
            in_feed.append((key, item))
            if not item_matches_when(pipeline.publish_when, item) or (
                migrated and held_by_republish(item, migrated)
            ):
                continue
            if (
                key in baseline
                or FeedItemRun.objects.filter(pipeline=pipeline, item_key=key).exists()
            ):
                continue
            try:
                run = FeedItemRun.objects.create(
                    pipeline=pipeline,
                    item_key=key,
                    item_title=item_title_for(item),
                    raw_item=item,
                    status=FeedItemRun.Status.DETECTED,
                )
            except IntegrityError:
                continue
            created += 1
            queue_mapping(run)

        _poll_item_changes(pipeline, in_feed)
        _note_poll(pipeline, "")
    except SoftTimeLimitExceeded:
        # poll_feed_pipeline writes what the owner reads. Nothing else has the limit.
        raise
    except Exception as exc:
        logger.exception("poll_pipeline failed for %s", pipeline.publication_seed_uid)
        _note_poll(pipeline, str(exc)[:2000])
        raise
    return created


def _poll_item_changes(
    pipeline: FeedPipeline,
    in_feed: list[tuple[str, dict[str, Any]]],
) -> None:
    """Read published items for changes, then settle those that stopped (0269)."""
    from permapress_api.auto_publish.item_updates import settle_updates  # noqa: PLC0415
    from permapress_api.auto_publish.item_updates import track_item_changes  # noqa: PLC0415

    now = timezone.now()
    try:
        track_item_changes(pipeline, in_feed, now)
        settle_updates(pipeline, now)
    except Exception:
        # New items still published; the next poll reads the changes again.
        logger.exception("item changes failed for pipeline %s", pipeline.pk)


def check_cooldown_seconds() -> int:
    return int(settings.FEED_CHECK_NOW_COOLDOWN_SECONDS)


class CheckRefusedError(ValueError):
    """Check now refused; `next_check_at` is set when it was too soon."""

    def __init__(self, msg: str, next_check_at: datetime | None = None) -> None:
        super().__init__(msg)
        self.next_check_at = next_check_at


# Matches poll_feed_pipeline's soft time limit.
FEED_TOO_SLOW_ERROR = "The feed took more than 90 seconds to read."


def claim_poll_slot(pipeline_id: int, now: datetime) -> bool:
    """
    Claim a poll of this pipeline at `now`, unless it is off, gone, on another chain
    or was polled within the cooldown. A conditional update, so of two pollers
    (beat, Check now, a backlogged beat) only one fetches the feed.
    """
    cooldown = timedelta(seconds=check_cooldown_seconds())
    return bool(
        FeedPipeline.objects.on_this_chain()
        .filter(pk=pipeline_id, enabled=True)
        .filter(Q(last_polled_at__isnull=True) | Q(last_polled_at__lte=now - cooldown))
        .update(last_polled_at=now),
    )


def check_now(pipeline: FeedPipeline) -> int:
    """
    Poll one pipeline now (0152). At most once per cooldown, counting beat polls.
    Claims the slot with a conditional update so two clicks can't both poll.
    """
    if not pipeline.enabled:
        msg = "Turn on to check the feed."
        raise CheckRefusedError(msg)
    now = timezone.now()
    cooldown = timedelta(seconds=check_cooldown_seconds())
    if not claim_poll_slot(pipeline.pk, now):
        pipeline.refresh_from_db(fields=["last_polled_at", "enabled"])
        if not pipeline.enabled:
            msg = "Turn on to check the feed."
            raise CheckRefusedError(msg)
        next_at = (pipeline.last_polled_at or now) + cooldown
        msg = "The feed was checked moments ago."
        raise CheckRefusedError(msg, next_check_at=next_at)
    pipeline.refresh_from_db()
    try:
        return poll_pipeline(pipeline)
    except Exception:  # noqa: BLE001
        # poll_pipeline already wrote last_error; the page shows it.
        return 0


def feed_items(feed_url: str) -> list[dict[str, Any]]:
    """
    Every item in the feed now, regardless of When (0149). Turn on stores their keys so
    the first poll can't seal what was already there.
    """
    items = parse_feed_xml(fetch_feed_xml(feed_url))
    return [item for item in items if isinstance(item, dict)]


def republished_item_keys(
    feed_url: str,
    migrated: list[tuple[str, set[str]]],
) -> list[str]:
    """The item_key of each item in the feed now that a Re-publish run holds."""
    from permapress_api.auto_publish.site_migration.ticker import held_by_republish  # noqa: PLC0415

    items = parse_feed_xml(fetch_feed_xml(feed_url))
    return [
        item_key_for(item)
        for item in items
        if isinstance(item, dict) and held_by_republish(item, migrated)
    ]


def compose_property_bag(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    *,
    migration: Migration | None = None,
    prefetched: dict[str, dict[str, Any]] | None = None,
    fetcher: Fetcher | None = None,
) -> dict[str, Any]:
    """Apply saved map + resolve overlays (same path as production ingest).

    A Re-publish's post maps under the Re-publish's author rule, and reuses the page
    it read at its turn (`prefetched`). Its Run test passes the `fetcher` whose budget
    caps the reads.
    """
    mapping_document = normalize_mapping_document(
        pipeline.mapping_document
        if isinstance(pipeline.mapping_document, dict)
        else {"version": 1, "sourceKind": "rss", "mappings": []},
    )
    authors = item_author(pipeline, raw_item, mapping_document, migration)
    bag = apply_mapping(
        raw_item=raw_item,
        mapping_document=mapping_document,
        targets=POST_FEED_MAP_TARGETS,
    )
    # Never from RSS. A Re-publish's post goes to the publication its owner signed for
    # (0320), which the feed may have left since; a feed item to the feed's own.
    source = pipeline if migration is None else migration
    bag["publication"] = source.publication_seed_uid
    # The sidecar matches lookup entries exactly; the authors step is the authority.
    bag = apply_author_resolution(bag, authors)
    bag = apply_resolve_mappings(bag, raw_item, mapping_document, prefetched, fetcher)
    bag = with_item_date(bag, raw_item)
    if migration is not None and not bag.get("importUrl"):
        # A Re-publish's post cites the page it was read from (0256's Original).
        link = raw_item.get("link")
        if isinstance(link, str) and _looks_like_http_url(link):
            bag["importUrl"] = link
    # Derive / assemble last: they read the title and body the steps above produced.
    return apply_derive_assemble(bag, raw_item, mapping_document, authors.byline)


def item_author(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
    migration: Migration | None = None,
) -> AuthorResolution:
    """Who this item names, under the choice for a name nobody assigned: the
    Re-publish's own for its posts when it has one, otherwise the pipeline's."""
    edge = authors_mapping(mapping_document)
    rule: Any = pipeline
    if migration is not None and migration.unassigned_author:
        rule = migration
    unassigned = rule.unassigned_author or UNASSIGNED_HOLD
    if unassigned == UNASSIGNED_AS_STAND_IN and (
        # The text a Re-publish's owner signs says it publishes no stand-ins (0320).
        migration is not None or not feature_on(STAND_INS_FLAG, pipeline.wallet_address)
    ):
        unassigned = UNASSIGNED_HOLD
    return resolve_item_author(
        item_name=source_value(raw_item, edge.get("sourceId")) if edge else "",
        mapping_document=mapping_document,
        unassigned=unassigned,
        unassigned_ref=rule.unassigned_author_ref,
        unassigned_name=rule.unassigned_author_name,
        # One sent whose entry isn't there: the send's outcome is unknown, or a page
        # left open saved the list without it.
        sent=(
            list(
                pipeline.stand_in_mints.filter(
                    Q(nonce_from_block__isnull=False) | ~Q(seed_uid=""),
                ).values_list("name", flat=True),
            )
            if unassigned == UNASSIGNED_AS_STAND_IN
            else ()
        ),
    )


def set_author_entries(pipeline: FeedPipeline, raw_entries: Any) -> None:
    """Write the authors lookup entries alone (0185). Releases nothing (0248).

    Not a map edit: the rest of the document, When and `enabled` are untouched, so
    Auto-publish keeps running. Held runs stay held until the author asks.
    """
    pipeline.mapping_document = with_author_entries(
        pipeline_mapping_document(pipeline),
        raw_entries,
    )
    pipeline.save(update_fields=["mapping_document"])


def release_held_author(
    pipeline: FeedPipeline,
    held_author: str,
    *,
    include_migration_runs: bool = True,
) -> list[FeedItemRun]:
    """Try again every run held for this name that the pipeline can now publish.

    Only when the author asks (0248). Each joins the publish queue, oldest first.
    A run is held for the name when its `held_author` is that name or its item's
    name splits to a part with it (0245). One still missing another part is not
    tried again: it stays held, now on that part.

    A feed run needs the pipeline on; a Re-publish run needs its Re-publish running
    or done, and is left out for support (``include_migration_runs=False``). Refused
    when none may go and some are held for the name, or the pipeline is off.
    """
    from permapress_api.auto_publish.site_migration.runs import RELEASABLE  # noqa: PLC0415

    key = author_key(held_author)
    mapping_document = pipeline_mapping_document(pipeline)
    released = []
    held = (
        FeedItemRun.objects.filter(pipeline=pipeline, status=FeedItemRun.Status.HELD)
        .exclude(held_author="")
        .select_related("migration")
        .order_by("created_at", "id")
    )
    matched: list[FeedItemRun] = []
    left_out = False
    for run in held:
        authors = item_author(pipeline, run.raw_item, mapping_document, run.migration)
        if author_key(run.held_author) != key and key not in {
            author_key(part) for part in authors.parts
        }:
            continue
        if run.migration_id and not include_migration_runs:
            left_out = True
            continue
        matched.append(run)
    if left_out and not matched:
        msg = "Support can't try a Re-publish post again."
        raise SupportRepublishRefusedError(msg)
    allowed = [
        run
        for run in matched
        if (
            run.migration.status in RELEASABLE
            if run.migration is not None
            else pipeline.enabled
        )
    ]
    # With the pipeline off, Release still answers 409 unless a Re-publish run may go.
    if not allowed and (matched or not pipeline.enabled):
        msg = "Turn the automation on to try these items again."
        raise RetryRefusedError(msg)
    for run in allowed:
        authors = item_author(pipeline, run.raw_item, mapping_document, run.migration)
        if authors.held:
            if author_key(authors.held_author) != author_key(run.held_author):
                FeedItemRun.objects.filter(
                    pk=run.pk,
                    status=FeedItemRun.Status.HELD,
                ).update(
                    held_author=authors.held_author,
                    error=authors.held_sentence,
                )
            continue
        try:
            released.append(retry_run(run))
        except RunMovedError:
            # Tried again or cancelled since it was read: the rest still go.
            continue
    return released


def parse_unassigned_author(
    data: dict[str, Any],
    stored: str = "",
) -> tuple[dict[str, str] | None, str | None]:
    """The 0184 choice from a pipeline write. None when the write leaves it alone.
    `stored` is the pipeline's own: a page sends it back with every save, so where
    stand-ins aren't served it is still kept, and holds."""
    if "unassignedAuthor" not in data:
        return None, None
    mode = data.get("unassignedAuthor")
    stand_ins = feature_served(STAND_INS_FLAG)
    if mode not in UNASSIGNED_CHOICES and not (
        mode == UNASSIGNED_AS_STAND_IN and (stand_ins or stored == mode)
    ):
        choices = (
            "hold, as_identity, name_only or as_stand_in"
            if stand_ins
            else "hold, as_identity or name_only"
        )
        return None, f"unassignedAuthor must be {choices}."
    ref = data.get("unassignedAuthorRef")
    name = data.get("unassignedAuthorName")
    ref = ref.strip() if isinstance(ref, str) else ""
    name = " ".join(name.split()) if isinstance(name, str) else ""
    if mode == "as_identity" and not ref:
        return None, "Choose the identity a name nobody assigned publishes as."
    if mode != "as_identity":
        ref, name = "", ""
    return {
        "unassigned_author": mode,
        "unassigned_author_ref": ref,
        "unassigned_author_name": name,
    }, None


def _mapping_entry(
    mapping_document: dict[str, Any],
    prop: str,
) -> dict[str, Any] | None:
    for entry in mapping_document.get("mappings") or []:
        if isinstance(entry, dict) and entry.get("propertyName") == prop:
            return entry
    return None


def missing_required(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
) -> list[str]:
    """Required Post targets this bag would seal empty.

    An assembled html with no body counts as empty: a headline alone is not a post.
    """
    missing = [name for name in REQUIRED_POST_TARGETS if _bag_field_empty(bag, name)]
    html_map = _mapping_entry(mapping_document, "html")
    if (
        "html" not in missing
        and html_map is not None
        and html_map.get("resolve") == "assemble"
        and not source_value(raw_item, html_map.get("sourceId"))
    ):
        missing.append("html")
    return missing


def _absent_source(
    name: str,
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
) -> str:
    """The item field `name` is mapped from, when this item doesn't have it."""
    entry = _mapping_entry(mapping_document, name)
    source_id = entry.get("sourceId") if entry else None
    if isinstance(source_id, str) and not source_value(raw_item, source_id):
        return _rss_field_key(source_id)
    return ""


def first_missing(
    missing: list[str],
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
) -> str:
    """The property held_sentence speaks of: the first whose source this item lacks,
    otherwise the first missing."""
    for name in missing:
        if _absent_source(name, raw_item, mapping_document):
            return name
    return missing[0] if missing else ""


def held_sentence(
    missing: list[str],
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
) -> str:
    """One run sentence for a held item, naming the field it lacked when we know it."""
    name = first_missing(missing, raw_item, mapping_document)
    field = _absent_source(name, raw_item, mapping_document)
    if field:
        return f"Missing {name}: this item has no {field}."
    if len(missing) == 1:
        return f"Missing {missing[0]}. Every post needs a title, slug and html."
    return f"Missing {', '.join(missing)}. Every post needs a title, slug and html."


def pipeline_mapping_document(pipeline: FeedPipeline) -> dict[str, Any]:
    return normalize_mapping_document(
        pipeline.mapping_document
        if isinstance(pipeline.mapping_document, dict)
        else {"version": 1, "sourceKind": "rss", "mappings": []},
    )


RETRYABLE_STATUSES = frozenset({FeedItemRun.Status.HELD, FeedItemRun.Status.FAILED})


def has_run_in_flight(pipeline: FeedPipeline) -> bool:
    """
    Whether Delete must wait for a run (0158). A run a dead worker left behind stops
    counting once its time is up, or that pipeline could never be deleted (0263).
    """
    from permapress_api.auto_publish.item_updates import update_in_flight  # noqa: PLC0415

    return moved_recently(
        FeedItemRun.objects.filter(
            pipeline=pipeline,
            status__in=FeedItemRun.IN_FLIGHT,
        ),
    ).exists() or update_in_flight(pipeline)


class RetryRefusedError(ValueError):
    """The run cannot be tried again; the message is the author-facing sentence."""


class RunMovedError(RetryRefusedError):
    """The run left Held or Failed since it was read."""


class SupportRepublishRefusedError(RetryRefusedError):
    """Support asked to release only Re-publish runs, which are the owner's alone."""


NEEDS_CHECK_REFUSED = (
    "Something was published for this item that we can't match to it. "
    "Support needs to check it before it can be tried again."
)


PARTIAL_NOT_CONTINUED = (
    "Only part of this post was published, and feed-publish has no record of "
    "sending it, so it can't send the rest."
)


def _record_seal(run: FeedItemRun, landed: dict[str, Any]) -> None:
    """
    Mark the run sealed, whoever holds its claim: what is on the chain is so. Once:
    a second reader of the same seal, or a run deleted meanwhile, changes nothing.
    """
    sealed = {
        "seed_uid": landed["seedUid"],
        "status": FeedItemRun.Status.SEALED,
        "error": "",
        "held_author": "",
        # What a change in the feed is read against, and the head an update expects
        # (0269). A seal found under a spent key reports no head: its updates wait for
        # the owner. A Re-publish read the post from its page, not the feed, so its
        # source is the item as the feed first shows it.
        "source_item": None if run.migration_id else run.raw_item,
        "head": landed.get("head"),
    }
    recorded = (
        FeedItemRun.objects.filter(pk=run.pk)
        .exclude(status=FeedItemRun.Status.SEALED)
        .update(**sealed)
    )
    if not recorded:
        return
    for name, value in sealed.items():
        setattr(run, name, value)
    if run.migration_id:
        _stamp_republish_seal(run, landed)
    # Its preserved copy follows on its own; it never holds up the seal (0264).
    mark_pending(run)


def _apply_landed(
    run: FeedItemRun,
    landed: dict[str, Any],
    claim: Claim,
    *,
    from_publish: bool = False,
) -> bool:
    """
    Act on what landed under the run's current nonce key. True when that settles the
    run (sealed, or left for a person) or the claim is lost; False when a publish may
    go ahead, under the same key (nothing landed, or parts without the Post) or the
    next one (a landed revert raised the try).
    """
    outcome = landed["outcome"]
    if outcome == "partial":
        if not from_publish:
            # Seed 0.8.4 sent the publish in parts and the one with the Post hasn't
            # landed. feed-publish keeps the Seed database that recorded the parts, so
            # a publish under the same key sends the rest.
            logger.info("run %s landed in part; publishing the rest", run.pk)
            return False
        # /publish answers this only from a sidecar that can't continue the parts
        # (older than Seed 0.8.4): sending again would only find the key spent.
        landed = {
            **landed,
            "outcome": "needs_check",
            "error": PARTIAL_NOT_CONTINUED,
        }
        outcome = "needs_check"
    if outcome == "sealed":
        _record_seal(run, landed)
        return True
    if outcome == "needs_check":
        # Never pick a uid: a person checks the transaction and edits the run.
        detail = landed.get("error") or "What landed can't be matched to this item."
        tx = landed.get("transactionHash")
        uids = landed.get("seedUids") or []
        parts = [detail]
        if tx:
            parts.append(f"Transaction {tx}.")
        if uids:
            parts.append(f"Seed uids: {', '.join(uids)}.")
        error = " ".join(parts)[:2000]
        claim.write(
            run,
            status=FeedItemRun.Status.FAILED,
            needs_check=True,
            error=error,
        )
        logger.warning("run %s needs a person: %s", run.pk, error)
        return True
    if outcome == "reverted":
        # The revert attested nothing but spent the key; the next publish needs a new
        # one, read from a new block.
        logger.info(
            "run %s: try %s reverted on chain (%s)",
            run.pk,
            run.publish_try,
            landed.get("transactionHash"),
        )
        # Raised from the value read, so two readers of one revert raise it once.
        next_key = {
            "publish_try": run.publish_try + 1,
            "nonce_from_block": None,
            "nonce_sender": "",
        }
        if not claim.rows().filter(publish_try=run.publish_try).update(**next_key):
            return True
        for name, value in next_key.items():
            setattr(run, name, value)
        return False
    return False


def _stamp_republish_seal(run: FeedItemRun, landed: dict[str, Any]) -> None:
    """A Re-publish post sealed: its candidate and the Re-publish say when."""
    now = timezone.now()
    sent = landed.get("bytesSent")
    MigrationCandidate.objects.filter(run=run).update(
        sealed_at=now,
        bytes_uploaded=sent if isinstance(sent, int) else None,
    )
    migration_id = run.migration_id
    assert migration_id is not None
    Migration.objects.filter(pk=migration_id).update(last_published_at=now)


def _look_up(run: FeedItemRun, claim: Claim) -> dict[str, Any] | None:
    """What landed under the run's key. None when the chain can't be read: the run
    fails, and Try again asks again."""
    assert run.nonce_from_block is not None
    try:
        return lookup_nonce_key(
            managed_address=run.nonce_sender,
            nonce_key=run.nonce_key,
            from_block=run.nonce_from_block,
        )
    except Exception as exc:
        logger.exception("nonce key lookup failed for run %s", run.pk)
        _settle(
            run,
            claim,
            FeedItemRun.Status.FAILED,
            f"Couldn't check whether an earlier try was published: {exc}",
        )
        return None


def _settle_nonce_key(run: FeedItemRun, claim: Claim) -> bool:
    """
    Before a run that has published under its key maps again, ask what landed under it.
    True when the run is settled (or the chain couldn't be read) and must not publish.
    """
    if run.nonce_from_block is None:
        return False
    landed = _look_up(run, claim)
    return landed is None or _apply_landed(run, landed, claim)


# What a stranded publish says when it neither sealed nor needs support.
STRANDED_PUBLISH = {
    "none": MAY_HAVE_GONE,
    "partial": (
        "Only part of this post went out before PermaPress stopped. Try again sends "
        "the rest."
    ),
    "reverted": (
        "The chain refused this post, so nothing was published. Try again sends it "
        "again."
    ),
}


def settle_stranded_publish(run_id: int) -> None:
    """
    Settle a ``publishing`` run whose worker died by what the chain shows under its
    nonce key. It never publishes: whatever hasn't sealed waits for Try again, which
    asks the chain again and sends under the same key unless a revert landed.
    """
    from permapress_api.auto_publish import stand_ins  # noqa: PLC0415

    claim = claim_settle(run_id, timezone.now())
    if claim is None:
        return
    run = FeedItemRun.objects.filter(pk=run_id).first()
    if run is None:
        return
    logger.warning("run %s was left publishing: settling it", run_id)
    if run.nonce_from_block is None:
        # The block is saved before anything is sent, so the post wasn't. A stand-in for
        # its author may have been.
        sentence = stand_ins.stranded_sentence(run) or NOTHING_SENT
        _settle(run, claim, FeedItemRun.Status.FAILED, sentence)
        return
    landed = _look_up(run, claim)
    if landed is None or _apply_landed(run, landed, claim):
        return
    sentence = STRANDED_PUBLISH[landed["outcome"]]
    _settle(run, claim, FeedItemRun.Status.FAILED, sentence)


def sent_publication(run: FeedItemRun) -> str:
    """The publication the run's post went out to under its nonce key, or "".

    That send may have landed or still land, and feed-publish continues the post it
    recorded under the key whatever a later bag says. So until a revert moves the run
    to its next key, the post belongs to this publication, not to one the feed was
    given since.
    """
    if run.nonce_from_block is None or not isinstance(run.property_bag, dict):
        return ""
    sent_to = run.property_bag.get("publication")
    return sent_to if isinstance(sent_to, str) else ""


NOT_RETRYABLE = "Only a held or failed item can be tried again."


def _take_for_retry(run: FeedItemRun, **fields: Any) -> None:
    """
    Move the run on from Held or Failed, if it is still the run that was read.

    The saved block is part of that: a run sent since keeps the bag that names the
    publication it went to. Raises ``RunMovedError`` when it isn't.
    """
    rows = FeedItemRun.objects.filter(
        pk=run.pk,
        status__in=RETRYABLE_STATUSES,
        needs_check=False,
        nonce_from_block=run.nonce_from_block,
    )
    if not rows.update(**fields):
        raise RunMovedError(NOT_RETRYABLE)
    for name, value in fields.items():
        setattr(run, name, value)


def retry_run(run: FeedItemRun) -> FeedItemRun:
    """
    Re-map a held or failed item with the pipeline's current map and When.
    The run keeps its item_key, so one feed item can never seal twice.

    A run that has published asks the chain what landed under its nonce key first
    (map_run, on the worker): a seal marks it sealed, a revert moves it to the next
    key, and nothing publishes again under the same key.
    """
    pipeline = run.pipeline
    if run.status not in RETRYABLE_STATUSES:
        raise RetryRefusedError(NOT_RETRYABLE)
    if run.needs_check:
        raise RetryRefusedError(NEEDS_CHECK_REFUSED)
    if run.migration_id:
        # A Re-publish run answers to its Re-publish, not to the pipeline's switch or
        # When: Inspect applied When, and an edit after approval changes nothing.
        from permapress_api.auto_publish.site_migration import runs  # noqa: PLC0415

        refusal = runs.retry_refusal(run)
        if refusal:
            raise RetryRefusedError(refusal)
        cache.delete(runs.busy_key(run.pk))
    elif not pipeline.enabled:
        msg = "Turn the automation on to try this item again."
        raise RetryRefusedError(msg)
    # A run that has published under its key may have landed: map_run asks the chain
    # first, then checks When, so a landed seal is never marked Skipped.
    elif run.nonce_from_block is None and not item_matches_when(
        pipeline.publish_when,
        run.raw_item,
    ):
        _take_for_retry(
            run,
            status=FeedItemRun.Status.SKIPPED,
            error=NO_LONGER_PASSES_WHEN,
        )
        return run

    fields: dict[str, Any] = {
        "status": FeedItemRun.Status.DETECTED,
        "error": "",
        "held_author": "",
        # Moved now: an old run's created_at is long past the window a run no worker
        # has started gets. Mapping restamps it.
        "queued_at": timezone.now(),
    }
    if run.nonce_from_block is None:
        fields["property_bag"] = None
    # Else the bag stays: it names the publication the post went out to.
    _take_for_retry(run, **fields)
    queue_mapping(run)
    return run


QUEUE_CANCELLED = "Taken out of the queue."


def cancel_run(run: FeedItemRun) -> FeedItemRun:
    """Take a queued run out of the publish queue before it starts (0248).

    It goes back to Held with Try again. The worker skips it: claim_publish takes
    only a run still awaiting_signer, so Cancel and the claim can't both win.
    """
    taken = FeedItemRun.objects.filter(
        pk=run.pk,
        status=FeedItemRun.Status.AWAITING_SIGNER,
    ).update(status=FeedItemRun.Status.HELD, error=QUEUE_CANCELLED, queued_at=None)
    run.refresh_from_db()
    if not taken:
        msg = "This item has already started publishing."
        raise RetryRefusedError(msg)
    return run


def _test_item_key(natural_key: str) -> str:
    """Namespaced key so Tested rows never block later seal runs."""
    prefix = f"__test__:{uuid.uuid4().hex}:"
    room = ITEM_KEY_MAX_LEN - len(prefix)
    return f"{prefix}{natural_key[: max(room, 0)]}"


def _save_tested_run(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    assessment: ItemAssessment,
    *,
    natural_key: str,
    migration: Migration | None = None,
) -> FeedItemRun:
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=_test_item_key(natural_key),
        item_title=item_title_for(raw_item),
        raw_item=raw_item,
        property_bag=assessment.bag,
        status=FeedItemRun.Status.TESTED,
        error=assessment.reason,
        held_author=assessment.held_author,
        new_stand_ins=list(assessment.new_stand_ins),
        seed_uid="",
        migration=migration,
    )


def dry_run_raw_item(  # noqa: PLR0913
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
    *,
    natural_key: str,
    migration: Migration | None = None,
    prefetched: dict[str, dict[str, Any]] | None = None,
    fetcher: Fetcher | None = None,
    error: str = "",
) -> tuple[FeedItemRun, dict[str, Any] | None]:
    """
    Map + resolve one item without sealing, and keep it as a Tested run (0118). With
    `error`, the item couldn't be read: the run carries that sentence and no bag.
    """
    from permapress_api.auto_publish.assessment import assess_item  # noqa: PLC0415
    from permapress_api.auto_publish.assessment import failed  # noqa: PLC0415

    assessment = (
        failed(error)
        if error
        else assess_item(
            pipeline,
            raw_item,
            migration=migration,
            prefetched=prefetched,
            fetcher=fetcher,
        )
    )
    run = _save_tested_run(
        pipeline,
        raw_item,
        assessment,
        natural_key=natural_key,
        migration=migration,
    )
    return run, assessment.bag


def dry_run_pipeline_item(
    pipeline: FeedPipeline,
    *,
    fetcher: Fetcher,
    item_index: int = 0,
    feed_url: str | None = None,
) -> tuple[FeedItemRun | None, ItemAssessment]:
    """
    Dry-run map + resolve for one feed item (0118). Persists a Tested run, or none for
    an item When leaves out; never seals. Every read comes out of the fetcher's budget:
    past it, OverBudgetError propagates and no run is saved.
    """
    from permapress_api.auto_publish.assessment import assess_feed_item  # noqa: PLC0415
    from permapress_api.auto_publish.assessment import failed  # noqa: PLC0415

    url = (feed_url or pipeline.feed_url or "").strip()
    raw_item: dict[str, Any] = {}
    natural_key = "unknown"
    try:
        if not url:
            msg = "Missing feed URL."
            raise ValueError(msg)  # noqa: TRY301
        if item_index < 0:
            msg = "itemIndex must be zero or greater."
            raise ValueError(msg)  # noqa: TRY301

        xml = fetcher.within_budget(url, lambda t: fetch_feed_xml(url, timeout=t))
        items = fetcher.within_budget(url, lambda t: parse_feed_xml(xml, timeout=t))
        if item_index >= len(items):
            msg = f"No feed item at index {item_index}."
            raise ValueError(msg)  # noqa: TRY301

        item = items[item_index]
        if not isinstance(item, dict):
            msg = "Feed item is not a map."
            raise TypeError(msg)  # noqa: TRY301
        raw_item = item
        natural_key = item_key_for(raw_item)
    except OverBudgetError:
        raise
    except Exception as exc:  # noqa: BLE001
        logger.info(
            "dry_run_pipeline_item failed for %s: %s",
            pipeline.publication_seed_uid,
            exc,
        )
        assessment = failed(str(exc))
    else:
        assessment = assess_feed_item(pipeline, raw_item, fetcher=fetcher)
        if assessment.outcome == "skip":
            return None, assessment
    run = _save_tested_run(pipeline, raw_item, assessment, natural_key=natural_key)
    return run, assessment


PREMIUM_LAPSED = "Premium lapsed"
NO_LONGER_PASSES_WHEN = "This item no longer passes When."


def _skip_if_other_chain(run: FeedItemRun, claim: Claim) -> bool:
    """A run queued under another chain's config is never sealed here (0156)."""
    if run.pipeline.chain_id == current_chain_id():
        return False
    _settle(
        run,
        claim,
        FeedItemRun.Status.SKIPPED,
        f"This feed publishes on chain {run.pipeline.chain_id}; "
        f"this server publishes on {current_chain_id()}.",
    )
    return True


def _skip_premium_lapsed(run: FeedItemRun, claim: Claim) -> bool:
    """Lapsed Premium stops new seals; it unpublishes nothing (0085)."""
    if wallet_is_premium(run.pipeline.wallet_address):
        return False
    # A Re-publish post was signed for: it fails, so Try again can publish it once
    # Premium is back. A feed item that arrived while lapsed is skipped (0222).
    _settle(
        run,
        claim,
        FeedItemRun.Status.FAILED if run.migration_id else FeedItemRun.Status.SKIPPED,
        PREMIUM_LAPSED,
    )
    return True


def map_run(run_id: int, *, link_checked: bool = False) -> None:  # noqa: PLR0911
    """Map a ``detected`` run and queue its publish. A late or repeated message for a
    run that has moved on does nothing. ``link_checked``: its feed's site has been read
    for the link back since the run began to wait (permapress 0345)."""
    claim = claim_mapping(run_id)
    if claim is None:
        return
    run = (
        FeedItemRun.objects.select_related("pipeline", "migration")
        .filter(pk=run_id)
        .first()
    )
    if run is None:
        # Its pipeline was deleted in this moment (0158).
        return
    if _skip_if_other_chain(run, claim):
        return
    # Before premium or the map: a try that landed is sealed whatever they say now.
    key_was_used = run.nonce_from_block is not None
    if _settle_nonce_key(run, claim):
        return
    pipeline = run.pipeline
    if _skip_premium_lapsed(run, claim):
        return
    if run.migration_id:
        _map_republish_run(run, claim)
        return
    if key_was_used and not item_matches_when(pipeline.publish_when, run.raw_item):
        # retry_run left this check to us for a run that had published (see there).
        _settle(run, claim, FeedItemRun.Status.SKIPPED, NO_LONGER_PASSES_WHEN)
        return
    if not feed_links.admit(run, claim, checked=link_checked):
        return
    _map_and_queue(run, claim)


def _map_republish_run(run: FeedItemRun, claim: Claim) -> None:
    """A Re-publish's post at its turn: read the page now, then map it as a feed item.

    No When check: Inspect applied it, and an edit after approval changes nothing
    approved. A paused Re-publish's run still maps: it had started.
    """
    from permapress_api.auto_publish.site_migration import runs  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.extract import ExtractFailedError  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.fetching import HostBusyError  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.urls import site_label  # noqa: PLC0415

    migration = run.migration
    assert migration is not None
    if migration.status == Migration.Status.CANCELLED:
        _settle(run, claim, FeedItemRun.Status.SKIPPED, runs.CANCELLED)
        return
    candidate = runs.candidate_for(run)
    if candidate is None:
        _settle(run, claim, FeedItemRun.Status.FAILED, runs.NO_CANDIDATE)
        return
    try:
        raw, prefetched = runs.read_page(candidate)
    except ExtractFailedError as exc:
        _settle(run, claim, FeedItemRun.Status.FAILED, exc.sentence)
        return
    except HostBusyError as exc:
        if not runs.requeue_busy(run, exc, claim):
            site = site_label(migration.scope)
            _settle(
                run,
                claim,
                FeedItemRun.Status.FAILED,
                f"{site} kept asking us to wait.",
            )
        return
    except Exception:
        logger.exception("Re-publish run %s: reading the page failed", run.pk)
        _settle(
            run,
            claim,
            FeedItemRun.Status.FAILED,
            republish_error(migration, READ_FAILED),
        )
        return
    if not claim.write(run, raw_item=raw, item_title=item_title_for(raw)):
        return
    _map_and_queue(run, claim, migration=migration, prefetched=prefetched)


# A Re-publish run's author reads a sentence, never an exception's text; the log
# keeps the exception.
READ_FAILED = "PermaPress couldn't read this post from {site}. Try again."
MAP_FAILED = "PermaPress couldn't shape this post from {site} with the map. Try again."
PUBLISH_FAILED = "PermaPress couldn't publish this post. Try again."


def republish_error(migration: Migration, sentence: str) -> str:
    from permapress_api.auto_publish.site_migration.urls import site_label  # noqa: PLC0415

    return sentence.format(site=site_label(migration.scope))


def _settle(run: FeedItemRun, claim: Claim, status: str, error: str) -> None:
    claim.write(run, status=status, error=error[:2000])


def _map_and_queue(
    run: FeedItemRun,
    claim: Claim,
    *,
    migration: Migration | None = None,
    prefetched: dict[str, dict[str, Any]] | None = None,
) -> None:
    """Map the run's item and queue its publish, or hold it (0184, 0248)."""
    pipeline = run.pipeline
    try:
        mapping_document = pipeline_mapping_document(pipeline)
        authors = item_author(pipeline, run.raw_item, mapping_document, migration)
        if authors.held:
            # Nothing is published under a name nobody chose; Assign releases it (0184).
            claim.write(
                run,
                status=FeedItemRun.Status.HELD,
                error=authors.held_sentence,
                held_author=authors.held_author,
            )
            return
        bag = compose_property_bag(
            pipeline,
            run.raw_item,
            migration=migration,
            prefetched=prefetched,
        )
        sent_to = sent_publication(run)
        if migration is None and sent_to:
            bag["publication"] = sent_to
        missing = missing_required(bag, run.raw_item, mapping_document)
        if missing:
            # Never seal a half-filled post; Try again re-maps with the current map.
            claim.write(
                run,
                property_bag=bag,
                status=FeedItemRun.Status.HELD,
                error=held_sentence(missing, run.raw_item, mapping_document),
            )
            return
        queued = claim.write(
            run,
            property_bag=bag,
            large=len(json.dumps(bag)) > constants.LARGE_BAG_BYTES,
            stand_ins_to_mint=authors.mint,
            status=FeedItemRun.Status.AWAITING_SIGNER,
            error="",
            queued_at=timezone.now(),
        )
        if not queued:
            return
        from permapress_api.auto_publish.tasks import publish_feed_item  # noqa: PLC0415

        publish_feed_item.delay(run.id)
    except Exception as exc:
        logger.exception("map_run failed for run %s", run.pk)
        _settle(
            run,
            claim,
            FeedItemRun.Status.FAILED,
            republish_error(migration, MAP_FAILED)
            if migration is not None
            else str(exc),
        )


def publish_run(run_id: int) -> bool:
    """Claim one run and publish it. False, and nothing sent, when it isn't queued.

    Workers don't call this: they publish under a turn (``turns.take``).
    """
    claim = claim_publish(run_id)
    if claim is None:
        return False
    publish_claimed(run_id, claim)
    return True


def publish_claimed(run_id: int, claim: Claim) -> None:  # noqa: C901, PLR0911
    """Seal a claimed run's mapped item with the wallet's automation session key."""
    from permapress_api.auto_publish import stand_ins  # noqa: PLC0415

    run = FeedItemRun.objects.select_related("pipeline").filter(pk=run_id).first()
    if run is None:
        return
    if run.property_bag is None:
        _settle(run, claim, FeedItemRun.Status.FAILED, "Missing property bag")
        return

    if _skip_if_other_chain(run, claim):
        return
    pipeline = run.pipeline
    if _skip_premium_lapsed(run, claim):
        return

    grant = get_grant_for_wallet(pipeline.wallet_address)
    if not is_grant_active(grant):
        _settle(
            run,
            claim,
            FeedItemRun.Status.FAILED,
            "Publish automation grant missing or inactive",
        )
        return
    assert grant is not None

    try:
        session_key = session_key_for_publish(grant)
        if not stand_ins.ready_to_publish(run, grant, session_key, claim):
            return
        # Twice at most: a key found spent by a landed revert moves to the next key,
        # which nothing has used.
        for _ in range(2):
            from_block = _pin_nonce_key(run, grant.managed_address, claim)
            # Last thing before the send: a run settled meanwhile isn't sent.
            if from_block is None or not claim.held():
                return
            landed = publish_property_bag(
                managed_address=grant.managed_address,
                session_key=session_key,
                property_bag=run.property_bag,
                nonce_key=run.nonce_key,
                from_block=from_block,
                executor_address=grant.executor_address,
            )
            if _apply_landed(run, landed, claim, from_publish=True):
                return
        msg = "Two tries in a row reverted on chain."
        raise RuntimeError(msg)  # noqa: TRY301
    except Exception as exc:
        # A timeout or an unknown outcome keeps the key and its block: the UserOp may
        # still land, and Try again asks the chain before it publishes.
        logger.exception("publish_run failed for run %s", run_id)
        _settle(
            run,
            claim,
            FeedItemRun.Status.FAILED,
            PUBLISH_FAILED if run.migration_id else str(exc),
        )


def _pin_nonce_key(run: FeedItemRun, sender: str, claim: Claim) -> int | None:
    """
    Save the block before the first publish under the run's key, and the sender it goes
    out from, before anything is sent: findPublishByNonceKey reads logs from that block,
    and a timeout must not lose it. A Try again under the same key keeps both. None
    when the claim was lost while the block was read: nothing is saved or sent.

    A grant moved to another ManagedAccount starts the key over on the new sender; a
    UserOp still pending from the old one is not covered.
    """
    if run.nonce_from_block is not None and run.nonce_sender == sender:
        return run.nonce_from_block
    block = read_block()
    saved = claim.write(run, nonce_from_block=block, nonce_sender=sender)
    return block if saved else None


def publish_run_stub(run_id: int) -> None:
    """Deprecated alias — use publish_run."""
    publish_run(run_id)
