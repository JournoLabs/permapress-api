"""Authors on a mapped feed: one lookup entry per name, and what a name nobody
assigned does (0183, 0184, 0185, 0244, 0245).

The feed-ingest sidecar's sync applyMapping drops a lookup miss without saying
so. This module is the authority instead: it matches by `author_key`, writes
the authors refs into the bag, and tells map_run when an item has to wait for
the author to say who wrote it.

Mirrors packages/app/src/helpers/feedMapLookup.ts, which matches with mapping's
`lookupKey`, and mapping 0.7.13's `splitLookupValue` / `resolveLookup`. Entries
are stored as `{value, refs}`, the refs in byline order (0244); a stored
`{value, ref}` reads as one ref.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from dataclasses import field
from dataclasses import replace
from typing import TYPE_CHECKING
from typing import Any

if TYPE_CHECKING:
    from collections.abc import Sequence

UNASSIGNED_HOLD = "hold"
UNASSIGNED_AS_IDENTITY = "as_identity"
UNASSIGNED_NAME_ONLY = "name_only"
# Publish it under a new stand-in (0251). Not in UNASSIGNED_CHOICES, which a Re-publish
# takes too: only a feed may choose it, where the stand-ins flag is on.
UNASSIGNED_AS_STAND_IN = "as_stand_in"
UNASSIGNED_CHOICES = (UNASSIGNED_HOLD, UNASSIGNED_AS_IDENTITY, UNASSIGNED_NAME_ONLY)

# mapping's SEPARATOR_PATTERNS: ` and ` only with whitespace around it, so
# "Anderson" stays whole; `&` and `,` split anywhere.
SPLIT_SEPARATOR_PATTERNS = {
    "and": r"\s+and\s+",
    "&": r"\s*&\s*",
    ",": r"\s*,\s*",
}


class AuthorsRefusedError(ValueError):
    """The entries can't be written; the message is the author-facing sentence."""


def normalize_name(raw: str) -> str:
    """mapping's `normalizeLookupKey`: NFC, whitespace collapsed, trimmed; case kept."""
    return " ".join(unicodedata.normalize("NFC", raw).split())


def author_key(raw: str) -> str:
    """Two strings name the same person when this matches: NFC, spaces, any case."""
    return normalize_name(raw).casefold()


def _fold(raw: str) -> str:
    """mapping's `fold`, for resemblance only: `author_key` with the accents gone."""
    decomposed = unicodedata.normalize("NFD", author_key(raw))
    return "".join(c for c in decomposed if not unicodedata.combining(c))


def _initial_of(short: list[str], full: list[str]) -> bool:
    """`short` is an initial and the surname of `full`: J. Okafor, Jide Okafor."""
    first = short[0].rstrip(".")
    return (
        len(short) >= 2  # noqa: PLR2004
        and len(full) >= 2  # noqa: PLR2004
        and len(first) == 1
        and full[0].startswith(first)
        and full[-1] == short[-1]
    )


def resembles(name: str, other: str) -> bool:
    """0183's *Looks like*: the same name, or an initial and the same surname. Either
    may be the short one, so neither mints a second stand-in for the other (0251)."""
    a, b = _fold(name), _fold(other)
    if a == b:
        return True
    parts, other_parts = a.split(" "), b.split(" ")
    return _initial_of(parts, other_parts) or _initial_of(other_parts, parts)


def authors_mapping(mapping_document: dict[str, Any]) -> dict[str, Any] | None:
    """The authors edge when it is a lookup on a source; otherwise None."""
    for entry in mapping_document.get("mappings") or []:
        if (
            isinstance(entry, dict)
            and entry.get("propertyName") == "authors"
            and entry.get("resolve") == "lookup"
            and entry.get("sourceId")
        ):
            return entry
    return None


def entry_refs(item: dict[str, Any]) -> list[str]:
    """A stored entry's refs in order, trimmed, empty and repeated ones dropped.

    `refs` when it is a list, else a legacy `ref` as one ref.
    """
    raw = item.get("refs")
    if not isinstance(raw, list):
        legacy = item.get("ref")
        raw = [legacy] if legacy is not None else []
    refs: list[str] = []
    for ref in raw:
        if not isinstance(ref, str):
            continue
        trimmed = ref.strip()
        if trimmed and trimmed not in refs:
            refs.append(trimmed)
    return refs


def normalize_split_block(raw: Any) -> dict[str, list[str]] | None:
    """The authors edge's `split` (0245): known separators, once each, in order.

    None when absent or empty: whole values only.
    """
    if not isinstance(raw, dict) or not isinstance(raw.get("separators"), list):
        return None
    separators: list[str] = []
    for sep in raw["separators"]:
        if sep in SPLIT_SEPARATOR_PATTERNS and sep not in separators:
            separators.append(sep)
    return {"separators": separators} if separators else None


def split_name(raw: str, separators: list[str]) -> list[str]:
    """The parts of `raw` between `separators`, normalized, empty parts dropped."""
    value = normalize_name(raw)
    patterns = [
        SPLIT_SEPARATOR_PATTERNS[s] for s in separators if s in SPLIT_SEPARATOR_PATTERNS
    ]
    if not value or not patterns:
        return [value] if value else []
    parts = re.split("|".join(patterns), value, flags=re.IGNORECASE)
    return [p for p in (normalize_name(part) for part in parts) if p]


def lookup_entries(edge: dict[str, Any] | None) -> list[dict[str, Any]]:
    """The edge's entries as `{value, refs}`, rows naming no ref left out."""
    lookup = edge.get("lookup") if isinstance(edge, dict) else None
    raw = lookup.get("entries") if isinstance(lookup, dict) else None
    if not isinstance(raw, list):
        return []
    entries = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        value, refs = e.get("value"), entry_refs(e)
        if isinstance(value, str) and value.strip() and refs:
            entries.append({"value": value, "refs": refs})
    return entries


def lookup_entry(entries: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    key = author_key(name)
    if not key:
        return None
    for entry in entries:
        if author_key(entry["value"]) == key:
            return entry
    return None


@dataclass(frozen=True)
class AuthorResolution:
    """What this item's authors are, and what its archive byline prints.

    `refs` None leaves the bag's authors alone (no authors map, or no name on the
    item). An empty list means the post names no identity. `unmatched` lists the
    parts of a split name that have no entry, in the name's order (0245);
    `held_author` is the one a held run waits on. `mint` lists the names that need a
    stand-in before the post can go out (0251); `refs` leaves them out until then.
    """

    name: str = ""
    refs: list[str] | None = None
    byline: str | None = None
    held: bool = False
    split: bool = False
    parts: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    mint: list[str] = field(default_factory=list)
    looks_like: str = ""

    @property
    def held_author(self) -> str:
        return self.unmatched[0] if self.split and self.unmatched else self.name

    @property
    def held_sentence(self) -> str:
        if self.looks_like:
            return f"{self.held_author} looks like {self.looks_like}. Say who wrote it."
        if self.split:
            return held_author_sentence(self.held_author, split_from=self.name)
        return held_author_sentence(self.name)


def _dedupe(refs: list[str]) -> list[str]:
    out: list[str] = []
    for ref in refs:
        if ref not in out:
            out.append(ref)
    return out


def _looks_like(
    name: str,
    entries: list[dict[str, Any]],
    sent: Sequence[str],
) -> str:
    """The string `name` resembles on the authors list, or among the stand-ins already
    `sent`, or "" (0251). A name sent before resembles no other: it has its own."""
    listed = [e["value"] for e in entries]
    if author_key(name) not in {author_key(other) for other in sent}:
        listed += sent
    return next((other for other in listed if resembles(name, other)), "")


def resolve_item_author(  # noqa: PLR0911, PLR0913
    *,
    item_name: str,
    mapping_document: dict[str, Any],
    unassigned: str,
    unassigned_ref: str,
    unassigned_name: str,
    sent: Sequence[str] = (),
) -> AuthorResolution:
    """`item_name` is the item's value for the authors source (services reads it).
    `sent` names the pipeline's stand-ins that are published, or may be.

    The whole name's entry wins. Without one, an edge with `split` looks each part
    up on its own, and the pipeline's choice applies to the parts that miss (0245).
    """
    edge = authors_mapping(mapping_document)
    if edge is None:
        return AuthorResolution()
    name = normalize_name(item_name)
    if not name:
        return AuthorResolution()
    entries = lookup_entries(edge)
    entry = lookup_entry(entries, name)
    if entry is not None:
        return AuthorResolution(
            name=name,
            refs=list(entry["refs"]),
            byline=entry["value"].strip(),
        )
    split = normalize_split_block(edge.get("split"))
    parts = split_name(name, split["separators"]) if split else [name]
    if len(parts) >= 2:  # noqa: PLR2004
        return _resolve_split(
            name=name,
            parts=parts,
            entries=entries,
            unassigned=unassigned,
            unassigned_ref=unassigned_ref,
            sent=sent,
        )
    if unassigned == UNASSIGNED_AS_STAND_IN:
        looks_like = _looks_like(name, entries, sent)
        return AuthorResolution(
            name=name,
            refs=[],
            byline=name,
            held=bool(looks_like),
            looks_like=looks_like,
            mint=[] if looks_like else [name],
        )
    if unassigned == UNASSIGNED_AS_IDENTITY and unassigned_ref:
        return AuthorResolution(
            name=name,
            refs=[unassigned_ref],
            byline=unassigned_name or name,
        )
    if unassigned == UNASSIGNED_NAME_ONLY:
        return AuthorResolution(name=name, refs=[], byline=name)
    # Hold, and as_identity with no identity to publish as: nothing is
    # published under a name nobody chose.
    return AuthorResolution(name=name, refs=[], byline=name, held=True)


def _resolve_split(  # noqa: PLR0913
    *,
    name: str,
    parts: list[str],
    entries: list[dict[str, Any]],
    unassigned: str,
    unassigned_ref: str,
    sent: Sequence[str],
) -> AuthorResolution:
    """A split name: each part's refs in the name's order; the byline is the name."""
    known: list[str] = []
    with_fallback: list[str] = []
    unmatched: list[str] = []
    for part in parts:
        entry = lookup_entry(entries, part)
        if entry is not None:
            known.extend(entry["refs"])
            with_fallback.extend(entry["refs"])
        else:
            unmatched.append(part)
            # The fallback stands in for this part only, in its place.
            if unassigned_ref:
                with_fallback.append(unassigned_ref)
    base = AuthorResolution(name=name, byline=name, split=True, parts=parts)
    if not unmatched:
        return replace(base, refs=_dedupe(known))
    if unassigned == UNASSIGNED_AS_STAND_IN:
        for part in unmatched:
            looks_like = _looks_like(part, entries, sent)
            if looks_like:
                return replace(
                    base,
                    refs=[],
                    held=True,
                    unmatched=[part],
                    looks_like=looks_like,
                )
        return replace(
            base,
            refs=_dedupe(known),
            unmatched=unmatched,
            mint=_dedupe(unmatched),
        )
    if unassigned == UNASSIGNED_AS_IDENTITY and unassigned_ref:
        return replace(base, refs=_dedupe(with_fallback), unmatched=unmatched)
    if unassigned == UNASSIGNED_NAME_ONLY:
        return replace(base, refs=_dedupe(known), unmatched=unmatched)
    # Hold (or as_identity with no identity): wait on the unknown parts only.
    return replace(base, refs=[], held=True, unmatched=unmatched)


def held_author_sentence(name: str, *, split_from: str | None = None) -> str:
    if split_from:
        return f"{name} isn't on the authors list (from “{split_from}”)."
    return f"{name} isn't on the authors list."


def apply_author_resolution(
    bag: dict[str, Any],
    resolution: AuthorResolution,
) -> dict[str, Any]:
    if resolution.refs is None:
        return bag
    out = {key: value for key, value in bag.items() if key != "authors"}
    if resolution.refs:
        out["authors"] = list(resolution.refs)
    return out


def normalize_entries(raw_entries: list[Any]) -> list[dict[str, Any]]:
    """`{value, refs}` rows, one per name: a later row for the same `author_key`
    replaces an earlier one. A legacy `{value, ref}` is written as `refs`; rows
    naming no ref are dropped.
    """
    by_key: dict[str, dict[str, Any]] = {}
    for item in raw_entries:
        if not isinstance(item, dict):
            continue
        value, refs = item.get("value"), entry_refs(item)
        if not isinstance(value, str) or not refs:
            continue
        value = normalize_name(value)
        if not value:
            continue
        by_key[author_key(value)] = {"value": value, "refs": refs}
    return list(by_key.values())


def with_author_entries(
    mapping_document: dict[str, Any],
    raw_entries: Any,
) -> dict[str, Any]:
    """The mapping document with the authors edge's entries replaced (0185).

    Nothing else in the document changes, the edge's `split` included: changing
    the transform is a map edit (0245) and goes through Save.
    """
    if not isinstance(raw_entries, list):
        msg = "entries must be a list."
        raise AuthorsRefusedError(msg)
    mappings = mapping_document.get("mappings")
    if not isinstance(mappings, list) or authors_mapping(mapping_document) is None:
        msg = "This map has no authors lookup."
        raise AuthorsRefusedError(msg)
    entries = normalize_entries(raw_entries)
    next_mappings = []
    for entry in mappings:
        if (
            isinstance(entry, dict)
            and entry.get("propertyName") == "authors"
            and entry.get("resolve") == "lookup"
        ):
            entry = {**entry, "lookup": {"entries": entries}}  # noqa: PLW2901
        next_mappings.append(entry)
    return {**mapping_document, "mappings": next_mappings}
