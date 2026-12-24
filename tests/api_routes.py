"""Every route under ``/api/``, read from the URL resolver."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import NamedTuple

from django.urls import URLPattern
from django.urls import get_resolver

if TYPE_CHECKING:
    from collections.abc import Iterator


class ApiRoute(NamedTuple):
    path: str
    # None for a function view, which can't derive from a base.
    view: type | None


def _walk(patterns, prefix: str) -> Iterator[ApiRoute]:
    for entry in patterns:
        path = prefix + str(entry.pattern)
        if isinstance(entry, URLPattern):
            callback = entry.callback
            view = getattr(callback, "cls", None) or getattr(
                callback,
                "view_class",
                None,
            )
            yield ApiRoute(path, view)
        else:
            yield from _walk(entry.url_patterns, path)


def api_routes() -> list[ApiRoute]:
    routes = _walk(get_resolver().url_patterns, "")
    # A regex route starts with ^, and must not slip past the prefix.
    return [r for r in routes if r.path.lstrip("^").startswith("api/")]
