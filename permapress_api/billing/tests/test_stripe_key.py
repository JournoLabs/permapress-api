"""Every Stripe call uses STRIPE_API_KEY from settings, whichever code ran first."""

from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe
from django.test import Client
from rest_framework import status

from permapress_api.billing import services
from permapress_api.handles import purchase

KEY = "rk_test_from_settings"
WALLET = "0x0000000000000000000000000000000000000001"
WEBHOOK_SECRET = "whsec_test"  # noqa: S105 -- a made-up test value


@pytest.fixture(autouse=True)
def fresh_process(settings, monkeypatch) -> None:
    """A process where no billing code has run: the SDK has no key yet."""
    settings.STRIPE_API_KEY = KEY
    monkeypatch.setattr(stripe, "api_key", None)


@pytest.mark.django_db
def test_a_handle_refund_sets_the_key_itself() -> None:
    keys: list[str | None] = []

    def retrieve(*args, **kwargs):
        keys.append(stripe.api_key)
        return {"latest_charge": {"amount_refunded": 0, "disputed": False}}

    bought = purchase.BoughtHandle(
        wallet=WALLET,
        payment_intent="pi_1",
        customer_id=None,
        handle=None,
        seed_uid=None,
    )
    with (
        mock.patch("stripe.PaymentIntent.retrieve", side_effect=retrieve),
        mock.patch(
            "stripe.Refund.create",
            side_effect=lambda **kw: keys.append(stripe.api_key),
        ),
    ):
        purchase.claim_or_refund(bought)
    assert keys == [KEY, KEY]


def test_a_refund_sets_the_key_itself() -> None:
    keys: list[str | None] = []
    with mock.patch(
        "stripe.Refund.create",
        side_effect=lambda **kw: keys.append(stripe.api_key),
    ):
        purchase._refund_payment("pi_1", "kaxline")  # noqa: SLF001
    assert keys == [KEY]


@pytest.mark.django_db
def test_a_replaced_checkout_customer_keeps_the_key() -> None:
    """The retry after a stale customer goes out under the settings' key too."""
    services.set_customer_mapping(WALLET, "cus_stale")
    keys: list[str | None] = []

    def create(**kwargs):
        keys.append(stripe.api_key)
        if kwargs["customer"] == "cus_stale":
            msg = "No such customer: 'cus_stale'"
            raise stripe.InvalidRequestError(msg, param="customer")
        return SimpleNamespace(url="https://checkout.test/s")

    with (
        mock.patch("stripe.checkout.Session.create", side_effect=create),
        mock.patch(
            "stripe.Customer.create",
            return_value=SimpleNamespace(id="cus_new"),
        ),
    ):
        services._create_checkout(WALLET, {})  # noqa: SLF001
    assert keys == [KEY, KEY]


@pytest.mark.django_db
def test_the_webhook_verifies_an_event_without_a_key(settings) -> None:
    """construct_event checks the signature with the webhook secret, not the API key."""
    settings.STRIPE_WEBHOOK_SECRET_FILE = ""
    settings.STRIPE_WEBHOOK_SECRET = WEBHOOK_SECRET
    body = json.dumps(
        {
            "id": "evt_signed",
            "object": "event",
            "type": "charge.refunded",
            "data": {"object": {"id": "ch_1", "refunded": False}},
        },
    )
    stamp = int(time.time())
    signature = hmac.new(
        WEBHOOK_SECRET.encode(),
        f"{stamp}.{body}".encode(),
        hashlib.sha256,
    ).hexdigest()
    res = Client().post(
        "/api/webhooks/stripe",
        data=body,
        content_type="application/json",
        HTTP_STRIPE_SIGNATURE=f"t={stamp},v1={signature}",
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"received": True}
    assert stripe.api_key is None
