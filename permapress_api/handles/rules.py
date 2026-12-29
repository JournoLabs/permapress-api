# ruff: noqa: RUF001 -- the sentences are shown to the reader with the app's typography
"""What a handle may be (permapress 0283). The sentences are the app's own words."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta

from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleReservation

MIN_LENGTH = 3
MAX_LENGTH = 30
# 0284: a retired handle keeps opening its page for a year.
RETIRED_OPENS_FOR = timedelta(days=365)
# 0285: Undo on the claim toast.
UNDO_SECONDS = 60
# A handle can open a different page this many times in any CHANGE_WINDOW (0303).
CHANGES_PER_YEAR = 3
CHANGE_WINDOW = timedelta(days=365)

# Every first path segment the site uses or may use, so a handle never reads as one
# of PermaPress's own pages.
RESERVED = frozenset(
    {
        "about",
        "admin",
        "api",
        "billing",
        "careers",
        # An API path segment: /api/handles/check.
        "check",
        "help",
        "identities",
        "login",
        "media",
        "network",
        "og",
        "portfolios",
        "posts",
        "pricing",
        "privacy",
        "publications",
        "read",
        "settings",
        "signin",
        "support",
        "terms",
        "www",
    },
)

_ALLOWED = re.compile(r"[a-z0-9-]+")
# The tail of a {slug}-{trunc} address (0083, 0084).
_TRUNC_TAIL = re.compile(r"-[0-9a-f]{8}$")

TOO_SHORT = "At least 3 characters."
TOO_LONG = "At most 30 characters."
NOT_ALLOWED = "Letters, numbers and hyphens only."
EDGE_HYPHEN = "Can’t start or end with a hyphen."
DOUBLE_HYPHEN = "One hyphen at a time."
TRUNC_TAIL = (
    "Can’t end in a hyphen and 8 letters or numbers. "
    "Other addresses on PermaPress end that way."
)
NOT_AVAILABLE = "This handle isn’t available."
TAKEN = "Taken."


@dataclass(frozen=True)
class Answer:
    handle: str
    answer: str  # available | taken | reserved | invalid
    reason: str | None = None

    def as_json(self) -> dict[str, str | None]:
        return {"handle": self.handle, "answer": self.answer, "reason": self.reason}


def normalize(raw: str) -> str:
    """Lowercased as typed (0283). Nothing else is changed."""
    return raw.lower()


def invalid_reason(handle: str) -> str | None:  # noqa: PLR0911
    if not _ALLOWED.fullmatch(handle):
        return NOT_ALLOWED
    if len(handle) < MIN_LENGTH:
        return TOO_SHORT
    if len(handle) > MAX_LENGTH:
        return TOO_LONG
    if handle.startswith("-") or handle.endswith("-"):
        return EDGE_HYPHEN
    if "--" in handle:
        return DOUBLE_HYPHEN
    if _TRUNC_TAIL.search(handle):
        return TRUNC_TAIL
    return None


def is_reserved(handle: str) -> bool:
    if handle in RESERVED:
        return True
    if "permapress" in handle.replace("-", ""):
        return True
    return HandleReservation.objects.filter(handle=handle).exists()


def check(raw: str) -> Answer:
    """The answer the claim field shows. Taken says nothing about who holds it."""
    handle = normalize(raw)
    reason = invalid_reason(handle)
    if reason:
        return Answer(handle, "invalid", reason)
    if is_reserved(handle):
        return Answer(handle, "reserved", NOT_AVAILABLE)
    # Retired or not: a handle is never claimed twice (0283).
    if Handle.objects.filter(handle=handle).exists():
        return Answer(handle, "taken", TAKEN)
    return Answer(handle, "available")
