"""The 401 bodies every billing-JWT route answers with (SPA contract)."""

from __future__ import annotations

import pytest
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework.test import APIRequestFactory

from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import wallet_from_request
from permapress_api.billing.jwt_utils import sign_billing_jwt

WALLET = "0x0000000000000000000000000000000000000001"

ROUTES = [
    "/api/billing/status",
    "/api/auto-publish/pipelines",
    "/api/handles",
]


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        (None, None),
        ("Basic abc", None),
        ("Bearer ", None),
        ("Bearer   ", None),
        ("Bearer abc ", "abc"),
    ],
)
def test_bearer_token(header: str | None, expected: str | None) -> None:
    request = APIRequestFactory().get("/")
    if header is not None:
        request.META["HTTP_AUTHORIZATION"] = header
    assert bearer_token(request) == expected


def test_wallet_from_request_valid() -> None:
    token = sign_billing_jwt(WALLET)
    request = APIRequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert wallet_from_request(request) == (WALLET, None)


@pytest.mark.django_db
@pytest.mark.parametrize("path", ROUTES)
@pytest.mark.parametrize(
    ("header", "body"),
    [
        (None, {"error": "Unauthorized"}),
        ("Bearer not-a-jwt", {"error": "Invalid token"}),
    ],
)
def test_routes_refuse_without_a_valid_token(
    path: str,
    header: str | None,
    body: dict[str, str],
    settings,
) -> None:
    settings.PERMAPRESS_ENV = "staging"  # handles are served there (features.json)
    client = APIClient()
    if header is not None:
        client.credentials(HTTP_AUTHORIZATION=header)
    res = client.get(path)
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert res.json() == body
