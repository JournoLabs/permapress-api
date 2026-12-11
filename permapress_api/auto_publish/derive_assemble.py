"""Derive (slug from title) and assemble (named-block html) apply (0125-0127).

Mirrors packages/app/src/helpers/feedMapDeriveAssemble.ts and slugify in
packages/imprint/src/slug.ts. The feed-ingest sidecar skips every resolve:* edge
and apply_resolve_mappings only runs extract / file, so without this step a
derive-only slug and an assembled html never reach a sealed bag.

Assemble decides what the archive says here and has feed-ingest's /archive write
it, which runs the SPA's own archive code, so the bytes match (0174, 0177).

Parity with the SPA is pinned by tests/fixtures/derive_assemble_parity.json,
generated from the TypeScript helper (see that file's `generatedBy`).
"""

from __future__ import annotations

import re
import unicodedata
from typing import Any

from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.ingest_client import assemble_archive

ASSEMBLE_ORDER = ("headline", "dek", "byline", "feature", "body")
# What rss-parser gives every RSS and Atom item. isoDate is there when the date parses.
ITEM_DATE_SOURCES = ("rss-isoDate", "rss-pubDate")

_INTRA_WORD_MARKS = re.compile("['\\u2019\\u2018\\u02bc\\u02bb\\u2032`]")
_DOT_IN_WORD = re.compile(r"(?<=[a-z0-9])\.(?=[a-z0-9])")
_NON_SLUG = re.compile(r"[^a-z0-9]+")


def slugify(raw: str) -> str:
    """Same output as @permapress/imprint slugify."""
    s = unicodedata.normalize("NFKD", raw)
    s = "".join(ch for ch in s if not ("̀" <= ch <= "ͯ"))
    s = s.lower()
    s = _INTRA_WORD_MARKS.sub("", s)
    s = _DOT_IN_WORD.sub("", s)
    s = _NON_SLUG.sub("-", s)
    s = s.strip("-")[:64]
    return s or "item"


def _string_prop(bag: dict[str, Any], key: str) -> str:
    value = bag.get(key)
    return value.strip() if isinstance(value, str) else ""


def _raw_key(source_id: str) -> str:
    return source_id[4:] if source_id.startswith("rss-") else source_id


def _scalar(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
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
    if isinstance(value, list) and value:
        return _scalar(value[0])
    return ""


def source_value(raw_item: dict[str, Any], source_id: str | None) -> str:
    """The value FieldMapper shows for an origin source id on this raw item."""
    if not source_id:
        return ""
    key = _raw_key(source_id)
    if key in raw_item:
        return _scalar(raw_item[key])
    # Media / enclosure ids carry an index: rss-media:content-0, rss-enclosure-0.
    base = re.sub(r"-\d+$", "", key)
    if base in raw_item:
        return _scalar(raw_item[base])
    if base == "enclosure" and "enclosures" in raw_item:
        return _scalar(raw_item["enclosures"])
    return ""


def _mapping_for(mappings: list[dict[str, Any]], prop: str) -> dict[str, Any] | None:
    for entry in mappings:
        if isinstance(entry, dict) and entry.get("propertyName") == prop:
            return entry
    return None


def apply_slug_derive(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
) -> dict[str, Any]:
    slug_map = _mapping_for(mappings, "slug")
    if slug_map is None:
        return bag
    from_title = slugify(_string_prop(bag, "title"))
    if slug_map.get("resolve") == "derive":
        return {**bag, "slug": from_title}
    mapped = source_value(raw_item, slug_map.get("sourceId"))
    if mapped:
        return {**bag, "slug": mapped}
    derive = slug_map.get("derive")
    if not isinstance(derive, dict) or derive.get("fallback") is not False:
        return {**bag, "slug": from_title}
    return bag


def ordered_assemble_blocks(blocks: list[str]) -> list[str]:
    return [b for b in ASSEMBLE_ORDER if b in blocks or b == "body"]


def default_assemble_blocks(mappings: list[dict[str, Any]]) -> list[str]:
    def has_source(prop: str) -> bool:
        return any(
            isinstance(m, dict) and m.get("propertyName") == prop and m.get("sourceId")
            for m in mappings
        )

    blocks = ["headline"]
    if has_source("summary"):
        blocks.append("dek")
    if has_source("authors") or has_source("datePublished"):
        blocks.append("byline")
    blocks.append("body")
    return blocks


def byline_names(
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
    byline: str | None = None,
) -> list[str]:
    """This item's author names; a lookup entry counts only when it matches.

    `byline` is what the authors step decided to print (0184): an entry's name, the
    identity a name nobody assigned publishes as, or the name itself.
    """
    if byline:
        return [byline]
    authors_map = _mapping_for(mappings, "authors")
    if authors_map is None:
        return []
    from_source = source_value(raw_item, authors_map.get("sourceId"))
    if not from_source:
        return []
    lookup = authors_map.get("lookup")
    entries = lookup.get("entries") if isinstance(lookup, dict) else None
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            value = entry.get("value")
            if isinstance(value, str) and author_key(value) == author_key(from_source):
                return [value.strip()]
    return [from_source]


def _date_published(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
) -> str:
    date_map = _mapping_for(mappings, "datePublished") or {}
    return _string_prop(bag, "datePublished") or source_value(
        raw_item,
        date_map.get("sourceId"),
    )


def with_item_date(bag: dict[str, Any], raw_item: dict[str, Any]) -> dict[str, Any]:
    """A post is dated by its feed item, whatever the map says (0259).

    A date the map produced stands. Without one the post would fall back to its seal
    time, so a late or retried item would sort as new.
    """
    if _string_prop(bag, "datePublished"):
        return bag
    for source_id in ITEM_DATE_SOURCES:
        date = source_value(raw_item, source_id)
        if date:
            return {**bag, "datePublished": date}
    return bag


def _feature_src(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
) -> str:
    mapped = _mapping_for(mappings, "featureImage")
    if mapped and mapped.get("sourceId"):
        value = source_value(raw_item, mapped["sourceId"])
        if value.lower().startswith(("http://", "https://")):
            return value
    bag_value = bag.get("featureImage")
    if isinstance(bag_value, str) and bag_value.strip():
        return bag_value.strip()
    if isinstance(bag_value, dict):
        url = bag_value.get("url")
        if isinstance(url, str) and url.strip():
            return url.strip()
    return ""


def _head_fields(
    block: str,
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
    byline: str | None = None,
) -> dict[str, Any]:
    """One head block's /archive fields; an empty field leaves its key out (0127)."""
    fields: dict[str, Any] = {}
    if block == "headline":
        fields["title"] = _string_prop(bag, "title")
    elif block == "dek":
        fields["summary"] = _string_prop(bag, "summary")
    elif block == "byline":
        fields["authors"] = byline_names(raw_item, mappings, byline)
        fields["datePublished"] = _date_published(bag, raw_item, mappings)
    elif block == "feature":
        fields["featureImage"] = _feature_src(bag, raw_item, mappings)
    return {key: value for key, value in fields.items() if value}


def archive_input(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mappings: list[dict[str, Any]],
    byline: str | None = None,
) -> dict[str, Any]:
    """What /archive is given: assembleStoredHtml's `archiveInput` for the same item."""
    html_map = _mapping_for(mappings, "html") or {}
    spec = html_map.get("assemble")
    raw_blocks = spec.get("blocks") if isinstance(spec, dict) else None
    blocks = ordered_assemble_blocks(
        raw_blocks
        if isinstance(raw_blocks, list)
        else default_assemble_blocks(mappings),
    )
    head: dict[str, Any] = {}
    for block in blocks:
        head.update(_head_fields(block, bag, raw_item, mappings, byline))
    body = source_value(raw_item, html_map.get("sourceId")) or _string_prop(bag, "html")
    return {"head": head, "body": body}


def apply_derive_assemble(
    bag: dict[str, Any],
    raw_item: dict[str, Any],
    mapping_document: dict[str, Any],
    byline: str | None = None,
) -> dict[str, Any]:
    """Slug derive, then html assemble. Runs after the sidecar and extract / file."""
    mappings = mapping_document.get("mappings")
    if not isinstance(mappings, list):
        return bag
    out = apply_slug_derive(bag, raw_item, mappings)
    html_map = _mapping_for(mappings, "html")
    if html_map and html_map.get("resolve") == "assemble":
        archive = archive_input(out, raw_item, mappings, byline)
        html = assemble_archive(head=archive["head"], body=archive["body"])
        out = {**out, "html": html}
    return out
