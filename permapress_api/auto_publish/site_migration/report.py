"""Staff's report on one Re-publish: how much discovery found, how well Inspect and
extract read it, how long each step took and what each post cost.

With a truth file (the fixture's ``/_truth.json``) discovery, Inspect and extraction
are scored against it; without one those sections are null. ``read_gas`` fills a
sealed post's missing gas once and saves it.
"""

from __future__ import annotations

import math
import re
import statistics
from collections import Counter
from datetime import UTC
from datetime import datetime
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from typing import Any

from django.utils.dateparse import parse_datetime

from permapress_api.auto_publish.authors import author_key
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.urls import canonicalize

if TYPE_CHECKING:
    from collections.abc import Callable
    from collections.abc import Iterable

    from permapress_api.auto_publish.models import Migration

WORD = re.compile(r"\w+")
State = MigrationCandidate.State
Access = MigrationCandidate.Access
MS = 1000


def _tokens(text: str) -> list[str]:
    return WORD.findall(text.lower())


def text_similarity(a: str, b: str) -> float:
    """Token F1 over lowercased words; 1.0 for two empty texts."""
    ta, tb = _tokens(a), _tokens(b)
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    common = sum((Counter(ta) & Counter(tb)).values())
    if not common:
        return 0.0
    precision, recall = common / len(ta), common / len(tb)
    return 2 * precision * recall / (precision + recall)


class _Reader(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.images = 0
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "img":
            self.images += 1
        elif tag in ("script", "style"):
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style") and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def _read(html: str) -> _Reader:
    reader = _Reader()
    reader.feed(html or "")
    reader.close()
    return reader


def html_text(html: str) -> str:
    return " ".join(" ".join(_read(html).parts).split())


def image_count(html: str) -> int:
    return _read(html).images


def _stats(values: Iterable[float]) -> dict[str, Any]:
    """p50 is the median, p95 the nearest rank."""
    xs = sorted(values)
    if not xs:
        return {"p50": None, "p95": None, "n": 0}
    p95 = xs[max(0, math.ceil(0.95 * len(xs)) - 1)]
    return {"p50": statistics.median(xs), "p95": p95, "n": len(xs)}


def _seconds(start: datetime | None, end: datetime | None) -> float | None:
    if start is None or end is None:
        return None
    return (end - start).total_seconds()


def _ratio(correct: int, compared: int) -> dict[str, Any]:
    return {
        "correct": correct,
        "compared": compared,
        "accuracy": correct / compared if compared else None,
    }


# ---- truth ------------------------------------------------------------------------


def _truth_index(migration: Migration, truth: dict) -> dict[str, dict]:
    """Every address a truth post is reachable at, canonicalised, to the post."""
    index: dict[str, dict] = {}
    for post in truth.get("posts") or []:
        for url in [
            post.get("canonicalUrl"),
            post.get("url"),
            *post.get("aliases", []),
        ]:
            if url:
                index.setdefault(canonicalize(url, migration.scope), post)
    return index


def _discovery(
    candidates: list[MigrationCandidate],
    index: dict[str, dict],
    truth: dict,
) -> dict[str, Any]:
    posts = [p for p in truth.get("posts") or [] if p.get("kind") == "post"]

    def score(cands: list[MigrationCandidate]) -> dict[str, Any]:
        matched = [index.get(c.canonical_url) for c in cands]
        found = {id(p) for p in matched if p is not None and p.get("kind") == "post"}
        hits = sum(1 for p in matched if p is not None)
        return {
            "recall": len(found) / len(posts) if posts else None,
            "precision": hits / len(cands) if cands else None,
            "candidates": len(cands),
            "found": len(found),
        }

    sources = sorted({c.discovered_by for c in candidates})
    return {
        "overall": {**score(candidates), "truthPosts": len(posts)},
        "bySource": {
            s: score([c for c in candidates if c.discovered_by == s]) for s in sources
        },
    }


def _same_date(candidate: datetime | None, truth: str | None) -> bool:
    parsed = parse_datetime(truth) if truth else None
    if candidate is None or parsed is None:
        return candidate is None and parsed is None
    return candidate.astimezone(UTC).date() == parsed.date()


def _access_right(candidate: str, truth: str | None) -> bool:
    if truth == "paywalled":
        return candidate == Access.PAYWALLED
    return candidate in (Access.PUBLIC, Access.UNKNOWN)


def _inspect(
    candidates: list[MigrationCandidate],
    index: dict[str, dict],
) -> dict[str, Any]:
    right: Counter[str] = Counter()
    compared = 0
    for c in candidates:
        post = index.get(c.canonical_url)
        if post is None or not c.inspected_at:
            continue
        compared += 1
        right["title"] += (c.title or "").strip() == (post.get("title") or "").strip()
        right["date"] += _same_date(c.date_published, post.get("datePublished"))
        right["authors"] += [author_key(n) for n in c.author_names] == [
            author_key(n) for n in post.get("authors") or []
        ]
        right["access"] += _access_right(c.access, post.get("access"))
    return {
        f: _ratio(right[f], compared) for f in ("title", "date", "authors", "access")
    }


def _extraction(
    candidates: list[MigrationCandidate],
    index: dict[str, dict],
) -> dict[str, Any]:
    posts: list[dict[str, Any]] = []
    for c in candidates:
        post = index.get(c.canonical_url)
        run = c.run
        html = (run.raw_item or {}).get("content:encoded") if run else None
        if post is None or not isinstance(html, str):
            continue
        want = len(post.get("images") or [])
        posts.append(
            {
                "url": c.canonical_url,
                "similarity": text_similarity(html_text(html), post.get("text") or ""),
                "images": image_count(html) / want if want else None,
            },
        )

    def summary(key: str) -> dict[str, Any]:
        xs: list[float] = [p[key] for p in posts if p[key] is not None]
        return {
            "p50": statistics.median(xs) if xs else None,
            "min": min(xs) if xs else None,
            "n": len(xs),
        }

    return {
        "posts": posts,
        "similarity": summary("similarity"),
        "images": summary("images"),
    }


# ---- without truth ------------------------------------------------------------------


def _times(
    migration: Migration,
    candidates: list[MigrationCandidate],
) -> dict[str, Any]:
    stages: dict[str, list[float]] = {
        k: [] for k in ("discover", "inspect", "extract", "map", "queue", "publish")
    }

    def add(stage: str, value: float | None) -> None:
        if value is not None:
            stages[stage].append(value)

    for c in candidates:
        add("discover", _seconds(migration.verified_at, c.discovered_at))
        add("inspect", c.inspected_ms / MS if c.inspected_ms is not None else None)
        add("extract", c.extracted_ms / MS if c.extracted_ms is not None else None)
        run = c.run
        if run is not None:
            add("map", _seconds(run.created_at, run.queued_at))
            add("queue", _seconds(run.queued_at, run.publishing_at))
            add("publish", _seconds(run.publishing_at, c.sealed_at))
    return {k: _stats(v) for k, v in stages.items()}


def _fill_gas(c: MigrationCandidate, read_gas: Callable[..., int | None]) -> None:
    run = c.run
    if run is None or run.nonce_from_block is None or not run.nonce_sender:
        return
    try:
        gas = read_gas(
            managed_address=run.nonce_sender,
            nonce_key=run.nonce_key,
            from_block=run.nonce_from_block,
        )
    except Exception:  # noqa: BLE001 - the report shows it as missing
        return
    if gas is not None:
        c.gas_used = gas
        MigrationCandidate.objects.filter(pk=c.pk).update(gas_used=gas)


def _cost(
    candidates: list[MigrationCandidate],
    read_gas: Callable[..., int | None] | None,
) -> dict[str, Any]:
    sealed = [
        c
        for c in candidates
        if c.run is not None and c.run.status == FeedItemRun.Status.SEALED
    ]
    for c in sealed:
        if c.gas_used is None and read_gas is not None:
            _fill_gas(c, read_gas)
    total_bytes = sum(c.bytes_uploaded or 0 for c in sealed)
    total_gas = sum(c.gas_used or 0 for c in sealed)
    n = len(sealed)
    return {
        "posts": [
            {"url": c.canonical_url, "bytes": c.bytes_uploaded, "gas": c.gas_used}
            for c in sealed
        ],
        "totals": {"posts": n, "bytes": total_bytes, "gas": total_gas},
        "perPost": {
            "bytes": total_bytes // n if n else None,
            "gas": total_gas // n if n else None,
        },
        "gasMissing": sum(1 for c in sealed if c.gas_used is None),
        # Seed reports no upload size yet; feed-publish's bytesSent is what it sent,
        # which a gateway may add to.
        "bytesUploadedIsLowerBound": True,
    }


def _failures(candidates: list[MigrationCandidate]) -> dict[str, Any]:
    excluded = Counter(
        c.excluded_reason
        for c in candidates
        if c.state == State.EXCLUDED and c.excluded_reason
    )
    runs = Counter(
        (c.run.error or c.run.status)
        for c in candidates
        if c.run is not None
        and c.run.status in (FeedItemRun.Status.FAILED, FeedItemRun.Status.SKIPPED)
    )
    return {"excluded": dict(excluded), "runs": dict(runs)}


def build_report(
    migration: Migration,
    truth: dict | None,
    read_gas: Callable[..., int | None] | None,
) -> dict[str, Any]:
    candidates = list(migration.candidates.select_related("run").order_by("pk"))
    index = _truth_index(migration, truth) if truth else None
    return {
        "discovery": _discovery(candidates, index, truth)
        if truth and index is not None
        else None,
        "inspect": _inspect(candidates, index) if index is not None else None,
        "extraction": _extraction(candidates, index) if index is not None else None,
        "time": _times(migration, candidates),
        "cost": _cost(candidates, read_gas),
        "failures": _failures(candidates),
    }
