"""Handles while tester-only (permapress 0305): per wallet, resolve open to all."""

from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.billing import services
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.handles.models import Handle
from permapress_api.handles.tests.conftest import STRANGER
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import uid
from permapress_api.testers.models import Tester

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("handles_testers")]

OK = status.HTTP_200_OK
NOT_FOUND = status.HTTP_404_NOT_FOUND


def _client(wallet: str | None) -> APIClient:
    c = APIClient()
    if wallet:
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    return c


@pytest.fixture
def tester(db) -> Tester:
    return Tester.objects.create(wallet_address=WALLET, features=["handles"])


@pytest.fixture
def setup(fake_chain, settings) -> None:
    for n in range(1, 5):
        fake_chain.attest(uid(n))
    settings.STRIPE_API_KEY = "rk_test_x"
    settings.STRIPE_PRICE_ID = "price_premium"
    settings.STRIPE_HANDLE_PRICE_ID = "price_handle"
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )
    Subscription.objects.create(
        wallet_address=STRANGER,
        stripe_customer_id="cus_y",
        status="active",
    )


def _row(handle: str, wallet: str, kind: str = "included") -> Handle:
    now = timezone.now()
    return Handle.objects.create(
        handle=handle,
        wallet_address=wallet,
        kind=kind,
        seed_uid=uid(1),
        schema="publication",
        claimed_at=now,
        pointed_at=now,
    )


def test_resolve_answers_signed_out() -> None:
    _row("kaxline", WALLET)
    res = _client(None).get("/api/handles/kaxline/resolve")
    assert res.status_code == OK
    assert res.json() == {"seedUid": uid(1), "schema": "publication"}
    assert _client(None).get("/api/handles/nobody/resolve").status_code == NOT_FOUND


def test_list_asks_for_a_token_then_a_tester(tester) -> None:
    assert _client(None).get("/api/handles").status_code == status.HTTP_401_UNAUTHORIZED
    assert _client(STRANGER).get("/api/handles").status_code == NOT_FOUND
    assert _client(WALLET).get("/api/handles").status_code == OK


def _calls(handle: str):
    buy = {
        "purchase": "handle",
        "handle": "bought",
        "seedUid": uid(2),
        "successUrl": "https://app.test/ok",
        "cancelUrl": "https://app.test/no",
    }
    return [
        ("get", "/api/handles/check?handle=kax", None, OK),
        ("post", "/api/handles", {"handle": "fresh", "seedUid": uid(1)}, 201),
        ("patch", f"/api/handles/{handle}", {"seedUid": uid(3)}, OK),
        ("post", f"/api/handles/{handle}/retire", None, OK),
        ("post", "/api/billing/checkout", buy, OK),
    ]


@pytest.mark.parametrize("index", range(5))
def test_every_wallet_view_is_per_wallet(setup, tester, index: int) -> None:
    # Bought, so the included claim is still free for the claim call.
    _row("mine", WALLET, kind="bought")
    _row("theirs", STRANGER, kind="bought")
    session = SimpleNamespace(url="https://checkout.test/s")
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch("stripe.checkout.Session.create", return_value=session),
    ):
        method, path, body, _ = _calls("theirs")[index]
        res = getattr(_client(STRANGER), method)(path, body, format="json")
        assert res.status_code == NOT_FOUND, res.content
        method, path, body, expected = _calls("mine")[index]
        res = getattr(_client(WALLET), method)(path, body, format="json")
        assert res.status_code == expected, res.content


def test_undo_is_per_wallet(setup, tester) -> None:
    _row("mine", WALLET)
    _row("theirs", STRANGER)
    assert _client(STRANGER).delete("/api/handles/theirs").status_code == NOT_FOUND
    res = _client(WALLET).delete("/api/handles/mine")
    assert res.status_code == status.HTTP_204_NO_CONTENT


def test_a_removed_tester_loses_the_views_at_once(tester) -> None:
    c = _client(WALLET)
    assert c.get("/api/handles").status_code == OK
    tester.delete()
    assert c.get("/api/handles").status_code == NOT_FOUND


def test_a_removed_tester_keeps_their_handle(tester) -> None:
    _row("kaxline", WALLET)
    tester.delete()
    assert _client(None).get("/api/handles/kaxline/resolve").status_code == OK


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/handles/check?handle=kax"),
        ("get", "/api/handles"),
        ("post", "/api/handles"),
        ("patch", "/api/handles/kaxline"),
        ("delete", "/api/handles/kaxline"),
        ("post", "/api/handles/kaxline/retire"),
        ("get", "/api/handles/kaxline/resolve"),
    ],
)
def test_off_entirely_is_404(settings, tester, method: str, path: str) -> None:
    settings.PERMAPRESS_ENV = "development"
    settings.DEBUG = False
    from permapress_api import features  # noqa: PLC0415

    features._flags()["handles"]["on"] = ["staging"]  # noqa: SLF001
    _row("kaxline", WALLET)
    assert getattr(_client(WALLET), method)(path).status_code == NOT_FOUND


def test_a_non_tester_buying_without_urls_is_404() -> None:
    res = _client(STRANGER).post(
        "/api/billing/checkout",
        {"purchase": "handle", "handle": "bought", "seedUid": uid(2)},
        format="json",
    )
    assert res.status_code == NOT_FOUND
