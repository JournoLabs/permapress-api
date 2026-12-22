"""Re-publish scope and canonical URLs.

The scope is the origin plus the path prefix discovery may read. A URL is in scope
when its host is the scope's host or its ``www.`` pair and its path starts with the
scope's path; the scheme is ignored. Candidates are unique on their canonical URL.
"""

from __future__ import annotations

from urllib.parse import parse_qsl
from urllib.parse import urlencode
from urllib.parse import urljoin
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

TRACKING_PARAMS = frozenset(
    {
        "ref",
        "source",
        "fbclid",
        "gclid",
        "dclid",
        "msclkid",
        "mc_cid",
        "mc_eid",
        "_hsenc",
        "_hsmi",
        "mkt_tok",
        "igshid",
        "yclid",
    },
)


class ScopeRefusedError(ValueError):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


def _bare_host(host: str) -> str:
    host = host.lower()
    return host.removeprefix("www.")


def _netloc_host(netloc: str) -> str:
    return netloc.rsplit("@", 1)[-1].lower()


def scope_for(source_url: str) -> str:
    raw = (source_url or "").strip()
    if not raw:
        msg = "Enter the address of your site."
        raise ScopeRefusedError(msg)
    if "://" not in raw:
        raw = "https://" + raw
    parts = urlsplit(raw)
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        msg = "Use an http or https address."
        raise ScopeRefusedError(msg)
    if parts.username is not None or parts.password is not None:
        msg = "Leave the name and password out of the address."
        raise ScopeRefusedError(msg)
    host = (parts.hostname or "").lower()
    if "." not in host.strip("."):
        msg = "That doesn't look like a site's address."
        raise ScopeRefusedError(msg)
    netloc = host if parts.port is None else f"{host}:{parts.port}"
    path = parts.path or "/"
    if not path.endswith("/"):
        path += "/"
    return urlunsplit((scheme, netloc, path, "", ""))


def in_scope(url: str, scope: str) -> bool:
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme.lower() not in ("http", "https"):
        return False
    s = urlsplit(scope)
    if _bare_host(_netloc_host(parts.netloc)) != _bare_host(_netloc_host(s.netloc)):
        return False
    path = parts.path or "/"
    return path.startswith(s.path) or (path + "/") == s.path


def site_label(scope: str) -> str:
    s = urlsplit(scope)
    label = _bare_host(_netloc_host(s.netloc)) + s.path
    return label.rstrip("/")


def refuse_out_of_scope(url: str, scope: str) -> None:
    if not in_scope(url, scope):
        site = site_label(scope)
        msg = f"This isn't on {site}. A Re-publish reads the site you linked."
        raise ScopeRefusedError(msg)


def _is_tracking(name: str) -> bool:
    lowered = name.lower()
    return lowered.startswith("utm_") or lowered in TRACKING_PARAMS


def canonicalize(url: str, scope: str, page_canonical: str | None = None) -> str:
    if page_canonical:
        resolved = urljoin(url, page_canonical.strip())
        if in_scope(resolved, scope):
            url = resolved
    parts = urlsplit(url.strip())
    s = urlsplit(scope)
    netloc = _netloc_host(parts.netloc)
    scope_netloc = _netloc_host(s.netloc)
    if _bare_host(netloc) == _bare_host(scope_netloc):
        netloc = scope_netloc
    scheme = s.scheme.lower() if in_scope(url, scope) else parts.scheme.lower()
    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/") or "/"
    query = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if not _is_tracking(k)
        ],
    )
    return urlunsplit((scheme, netloc, path, query, ""))
