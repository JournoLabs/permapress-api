"""Reading Stripe objects and webhook payloads, whether StripeObject or dict.

Imports nothing from the apps, so billing and handles can both use it.
"""

from __future__ import annotations

from typing import Any


def event_object_dict(obj: object) -> dict[str, Any]:
    """Normalize webhook data.object to a plain dict (StripeObject has no .get)."""
    if isinstance(obj, dict):
        return obj
    to_dict = getattr(obj, "to_dict", None)
    if callable(to_dict):
        return to_dict()
    return dict(obj)  # type: ignore[call-overload]


def stripe_field(obj: Any, key: str, default: Any = None) -> Any:
    """Read a field from a StripeObject or dict without using .get on StripeObject."""
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(key, default)
    try:
        return obj[key]
    except KeyError, TypeError:
        return default


def object_id(raw: object) -> str | None:
    """The id of an expandable field: the id string itself, or the object's ``id``."""
    if isinstance(raw, str):
        return raw
    if isinstance(raw, dict):
        value = raw.get("id")
        return value if isinstance(value, str) else None
    return None
