"""The Stripe SDK with its key set, and reading its objects and webhook payloads,
whether StripeObject or dict.

Imports nothing from the apps, so billing and handles can both use it.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Any

import stripe
from django.conf import settings

if TYPE_CHECKING:
    from types import ModuleType


def stripe_client() -> ModuleType:
    """The ``stripe`` module with ``STRIPE_API_KEY`` set. Every call to Stripe goes
    through this, so none depends on another having set the key first."""
    stripe.api_key = settings.STRIPE_API_KEY
    return stripe


def price_configured(price_id: str) -> bool:
    """Whether this deployment can sell ``price_id``: Stripe has a key, and the value
    is a Price id, not blank or a Product id (``prod_``)."""
    return bool(settings.STRIPE_API_KEY) and price_id.startswith("price_")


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
