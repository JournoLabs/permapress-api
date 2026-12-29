"""Whose address a request came from, behind Traefik and the web app's Vercel proxy."""

from __future__ import annotations

import pytest
from django.test import RequestFactory
from django.test import override_settings

from permapress_api.client_ip import address_key
from permapress_api.client_ip import client_ip

SECRET = "made-up-proxy-secret"  # noqa: S105
VERCEL = "192.0.2.1"
VISITOR = "203.0.113.7"


def _ip(**headers: str) -> str:
    return client_ip(RequestFactory().get("/", REMOTE_ADDR="10.0.0.2", **headers))


@override_settings(WEB_PROXY_SECRET=SECRET)
@pytest.mark.parametrize("visitor", [VISITOR, "2001:db8::7"])
def test_the_web_proxys_header_names_the_visitor(visitor: str) -> None:
    got = _ip(
        HTTP_X_PERMAPRESS_CLIENT_IP=visitor,
        HTTP_X_PERMAPRESS_PROXY_SECRET=SECRET,
        HTTP_X_FORWARDED_FOR=VERCEL,
    )
    assert got == visitor


@pytest.mark.parametrize(
    ("ours", "sent"),
    [
        (SECRET, {"HTTP_X_PERMAPRESS_PROXY_SECRET": "guess"}),
        (SECRET, {"HTTP_X_PERMAPRESS_PROXY_SECRET": "gu\xe9ss"}),
        (SECRET, {}),
        ("", {"HTTP_X_PERMAPRESS_PROXY_SECRET": ""}),
        ("", {}),
    ],
)
def test_the_header_counts_for_nothing_without_the_secret(
    ours: str,
    sent: dict[str, str],
) -> None:
    with override_settings(WEB_PROXY_SECRET=ours):
        got = _ip(
            HTTP_X_PERMAPRESS_CLIENT_IP=VISITOR,
            HTTP_X_FORWARDED_FOR=VERCEL,
            **sent,
        )
    assert got == VERCEL


@override_settings(WEB_PROXY_SECRET=SECRET)
@pytest.mark.parametrize("value", ["", "not-an-address", "203.0.113.7, 192.0.2.1"])
def test_a_value_that_is_not_one_address_is_ignored(value: str) -> None:
    got = _ip(
        HTTP_X_PERMAPRESS_CLIENT_IP=value,
        HTTP_X_PERMAPRESS_PROXY_SECRET=SECRET,
        HTTP_X_FORWARDED_FOR=VERCEL,
    )
    assert got == VERCEL


def test_a_direct_caller_is_the_address_traefik_wrote_last() -> None:
    assert _ip(HTTP_X_FORWARDED_FOR=f"198.51.100.9, {VISITOR}") == VISITOR


def test_without_a_proxy_it_is_the_connection() -> None:
    assert _ip() == "10.0.0.2"


@pytest.mark.parametrize(
    ("ip", "key"),
    [
        (VISITOR, VISITOR),
        # A visitor on IPv6 holds a whole /64.
        ("2001:db8:1:2:aaaa::1", "2001:db8:1:2::"),
        ("2001:db8:1:2:bbbb::9", "2001:db8:1:2::"),
        ("::ffff:203.0.113.7", VISITOR),
        ("", ""),
    ],
)
def test_the_address_a_limit_counts_by(ip: str, key: str) -> None:
    assert address_key(ip) == key
