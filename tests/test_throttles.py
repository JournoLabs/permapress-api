"""Limits on sign-in, imports, portfolio lookups and the handle check."""

from __future__ import annotations

from typing import Any

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.billing.jwt_utils import sign_billing_jwt

ADA = "0x" + "ab" * 20
BEN = "0x" + "cd" * 20
HOME = "203.0.113.7"
CAFE = "203.0.113.8"
BLOCKED = status.HTTP_429_TOO_MANY_REQUESTS

IMPORT = "/api/fetch-text"
LOOKUP = "/api/portfolio/resolve"
IMAGES = "/api/portfolio/images"
PAYLOAD = "/api/auth/payload"
LOGIN = "/api/auth/login"
HANDLE = "/api/handles/check"
pytestmark = pytest.mark.django_db  # the handle check reads its feature flag

POSTED = {LOOKUP, IMAGES, LOGIN}


@pytest.fixture(autouse=True)
def _empty_cache() -> None:
    """Limits count in the cache, and one test's requests must not reach the next."""
    cache.clear()


def ask(path: str, *, wallet: str | None = None, ip: str = HOME) -> Any:
    """A request the view refuses at once, 400 or 401, so that none leaves the test."""
    client = APIClient()
    if wallet:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    send = client.post if path in POSTED else client.get
    return send(path, HTTP_X_FORWARDED_FOR=ip)


def is_blocked(path: str, **who: Any) -> bool:
    return ask(path, **who).status_code == BLOCKED


def test_the_limits_we_ship(settings) -> None:
    names = {
        "FETCH_TEXT_THROTTLE_RATE": "60/hour",
        "FETCH_TEXT_IP_THROTTLE_RATE": "120/hour",
        "PORTFOLIO_THROTTLE_RATE": "60/hour",
        "PORTFOLIO_IP_THROTTLE_RATE": "120/hour",
        "REMOTE_READ_THROTTLE_RATE": "3000/hour",
        "SIGN_IN_IP_THROTTLE_RATE": "60/hour",
        "HANDLE_CHECK_THROTTLE_RATE": "120/hour",
        "HANDLE_CHECK_IP_THROTTLE_RATE": "240/hour",
    }
    assert {name: getattr(settings, name) for name in names} == names


@pytest.mark.parametrize(
    ("path", "setting"),
    [
        (IMPORT, "FETCH_TEXT_THROTTLE_RATE"),
        (LOOKUP, "PORTFOLIO_THROTTLE_RATE"),
        (IMAGES, "PORTFOLIO_THROTTLE_RATE"),
        (HANDLE, "HANDLE_CHECK_THROTTLE_RATE"),
    ],
)
def test_a_wallet_past_its_limit_is_told_when_to_come_back(
    path: str,
    setting: str,
) -> None:
    with override_settings(**{setting: "2/minute"}):
        for ip in (HOME, CAFE):
            assert not is_blocked(path, wallet=ADA, ip=ip)
        refused = ask(path, wallet=ADA)
        assert refused.status_code == BLOCKED
        assert refused.json() == {"error": "Too many requests. Try again later."}
        assert 0 < int(refused["Retry-After"]) <= 60  # noqa: PLR2004
        assert not is_blocked(path, wallet=BEN)


@pytest.mark.parametrize(
    ("path", "setting"),
    [
        (IMPORT, "FETCH_TEXT_IP_THROTTLE_RATE"),
        (LOOKUP, "PORTFOLIO_IP_THROTTLE_RATE"),
        (HANDLE, "HANDLE_CHECK_IP_THROTTLE_RATE"),
    ],
)
def test_two_wallets_at_one_address_share_its_limit(path: str, setting: str) -> None:
    with override_settings(**{setting: "2/minute"}):
        assert not is_blocked(path, wallet=ADA)
        assert not is_blocked(path, wallet=BEN)
        assert is_blocked(path, wallet=ADA)
        assert not is_blocked(path, wallet=ADA, ip=CAFE)


@override_settings(SIGN_IN_IP_THROTTLE_RATE="2/minute")
def test_sign_in_is_limited_by_address() -> None:
    assert not is_blocked(PAYLOAD)
    assert not is_blocked(LOGIN)
    refused = ask(LOGIN)
    assert refused.status_code == BLOCKED
    assert refused.json() == {"error": "Too many requests. Try again later."}
    assert is_blocked(PAYLOAD)
    assert not is_blocked(PAYLOAD, ip=CAFE)


@override_settings(
    SIGN_IN_IP_THROTTLE_RATE="2/minute",
    WEB_PROXY_SECRET="made-up-proxy-secret",  # noqa: S106
)
def test_visitors_to_the_web_app_are_counted_apart() -> None:
    def from_the_web(visitor: str) -> int:
        return (
            APIClient()
            .get(
                PAYLOAD,
                HTTP_X_FORWARDED_FOR="192.0.2.1",
                HTTP_X_PERMAPRESS_CLIENT_IP=visitor,
                HTTP_X_PERMAPRESS_PROXY_SECRET="made-up-proxy-secret",  # noqa: S106
            )
            .status_code
        )

    for _ in range(2):
        assert from_the_web(HOME) != BLOCKED
    assert from_the_web(HOME) == BLOCKED
    assert from_the_web(CAFE) != BLOCKED


@override_settings(REMOTE_READ_THROTTLE_RATE="2/minute")
def test_imports_and_portfolio_lookups_share_one_limit_for_everyone() -> None:
    assert not is_blocked(IMPORT, wallet=ADA)
    assert not is_blocked(LOOKUP, wallet=BEN, ip=CAFE)
    assert is_blocked(IMAGES, wallet=ADA)
    assert is_blocked(IMPORT, wallet=BEN, ip=CAFE)


@override_settings(
    FETCH_TEXT_THROTTLE_RATE="1/minute",
    REMOTE_READ_THROTTLE_RATE="2/minute",
)
def test_refused_requests_do_not_use_up_everyones_limit() -> None:
    for _ in range(4):
        ask(IMPORT, wallet=ADA)
    for _ in range(4):
        assert ask(IMPORT, ip=CAFE).status_code == status.HTTP_401_UNAUTHORIZED
    assert not is_blocked(LOOKUP, wallet=BEN)
