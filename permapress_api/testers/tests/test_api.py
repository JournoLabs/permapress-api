from datetime import UTC
from datetime import datetime
from datetime import timedelta

import jwt
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api import features
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.testers.models import Tester

pytestmark = pytest.mark.django_db

W = "0x" + "ab" * 20
URL = "/api/auth/features"


@pytest.fixture(autouse=True)
def _flags(settings, monkeypatch) -> None:
    flags = {"x": {"on": ["staging"], "testers": ["production"]}}
    monkeypatch.setattr(features, "_flags", lambda: flags)
    settings.PERMAPRESS_ENV = "production"


def _get(token: str | None = None):
    client = APIClient()
    if token:
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client.get(URL)


def test_no_token_is_401() -> None:
    assert _get().status_code == status.HTTP_401_UNAUTHORIZED


def test_bad_token_is_401() -> None:
    assert _get("not-a-jwt").status_code == status.HTTP_401_UNAUTHORIZED


def test_a_tester_gets_their_flags_uncached() -> None:
    Tester.objects.create(wallet_address=W, features=["x"])
    res = _get(sign_billing_jwt(W))
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"features": ["x"]}
    assert res["Cache-Control"] == "no-store"


def test_a_mixed_case_sub_matches(settings) -> None:
    Tester.objects.create(wallet_address=W, features=["x"])
    now = datetime.now(tz=UTC)
    token = jwt.encode(
        {"sub": "0x" + "AB" * 20, "iat": now, "exp": now + timedelta(hours=1)},
        settings.BILLING_JWT_SECRET,
        algorithm="HS256",
    )
    assert _get(token).json() == {"features": ["x"]}


def test_a_non_tester_gets_none() -> None:
    res = _get(sign_billing_jwt(W))
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"features": []}


def test_flags_on_for_everyone_are_not_listed(settings) -> None:
    settings.PERMAPRESS_ENV = "staging"
    Tester.objects.create(wallet_address=W, features=["x"])
    assert _get(sign_billing_jwt(W)).json() == {"features": []}
