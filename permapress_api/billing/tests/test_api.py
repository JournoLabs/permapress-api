from __future__ import annotations

import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest import mock

import jwt
import pytest
import stripe
from django.test import Client
from eth_account import Account
from eth_account.messages import encode_defunct
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.jwt_utils import verify_billing_jwt
from permapress_api.billing.models import Customer
from permapress_api.billing.models import StripeEvent
from permapress_api.billing.models import Subscription
from permapress_api.billing.services import friendly_checkout_error
from permapress_api.billing.siwe import create_login_message
from permapress_api.billing.siwe import generate_login_payload
from permapress_api.billing.siwe import normalize_wallet
from permapress_api.billing.siwe import verify_login_payload
from permapress_api.billing.views import capabilities

PERIOD_END = 1_700_000_000


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture
def wallet() -> str:
    return "0x0000000000000000000000000000000000000001"


@pytest.mark.django_db
def test_health(api_client: APIClient, settings) -> None:
    settings.DEPLOY_SHA = "410dbd95f7a4edd308013d33d9fded5a86508038"
    settings.DEPLOY_VERSION = "1284"
    settings.SEED_SDK_VERSION = "0.8.0"
    settings.CHAIN_ID = 11155420
    settings.STRIPE_API_KEY = "rk_test_x"
    settings.STRIPE_PRICE_ID = "price_x"
    settings.PERMAPRESS_ENV = "staging"
    res = api_client.get("/health")
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "ok": True,
        "sha": "410dbd95f7a4edd308013d33d9fded5a86508038",
        "version": "1284",
        "seedSdk": "0.8.0",
        "chainId": 11155420,
        "environment": "staging",
        # archive-migration, feed-item-updates, feed-link-back, handles,
        # owner-removes-key and stand-ins are on in staging (features.json).
        "capabilities": [
            "archive-migration",
            "auth",
            "auto-publish",
            "auto-publish.test-outcome",
            "beta",
            "billing",
            "feed-item-updates",
            "feed-link-back",
            "handles",
            "keys-to-remove",
            "stand-ins",
        ],
    }


@pytest.mark.django_db
def test_health_without_stripe_or_sha(api_client: APIClient, settings) -> None:
    settings.DEPLOY_SHA = ""
    settings.STRIPE_API_KEY = ""
    body = api_client.get("/health").json()
    assert body["sha"] is None
    assert "billing" not in body["capabilities"]
    assert "auto-publish.test-outcome" in body["capabilities"]


@pytest.mark.parametrize(
    ("key", "price", "listed"),
    [
        ("rk_test_x", "price_x", True),
        ("rk_test_x", "prod_x", False),
        ("rk_test_x", "", False),
        ("", "price_x", False),
    ],
)
def test_billing_is_listed_only_when_its_price_can_be_sold(
    settings,
    key: str,
    price: str,
    listed: bool,  # noqa: FBT001
) -> None:
    settings.STRIPE_API_KEY = key
    settings.STRIPE_PRICE_ID = price
    assert ("billing" in capabilities()) is listed


@pytest.mark.django_db
def test_version_is_health_under_api(api_client: APIClient, settings) -> None:
    settings.DEPLOY_VERSION = "1284"
    settings.SEED_SDK_VERSION = "0.8.0"
    res = api_client.get("/api/version")
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["version"] == "1284"
    assert res.json()["seedSdk"] == "0.8.0"


@pytest.mark.django_db
def test_auth_payload_and_login_roundtrip(api_client: APIClient, settings) -> None:
    account = Account.create()
    address = normalize_wallet(account.address)

    res = api_client.get("/api/auth/payload", {"address": address, "chainId": "1"})
    assert res.status_code == status.HTTP_200_OK
    payload = res.json()["payload"]
    assert payload["domain"] == settings.AUTH_DOMAIN
    assert payload["address"] == address

    message = create_login_message(payload)
    signed = account.sign_message(encode_defunct(text=message))
    login = api_client.post(
        "/api/auth/login",
        {"payload": payload, "signature": signed.signature.to_0x_hex()},
        format="json",
    )
    assert login.status_code == status.HTTP_200_OK
    body = login.json()
    assert body["wallet"] == address
    assert verify_billing_jwt(body["token"]) == address


def test_jwt_sign_verify(settings) -> None:
    token = sign_billing_jwt("0xabc")
    assert verify_billing_jwt(token) == "0xabc"
    with pytest.raises(jwt.PyJWTError):
        verify_billing_jwt(token + "x")


def test_siwe_rejects_wrong_domain(settings) -> None:
    payload = generate_login_payload("0x0000000000000000000000000000000000000001")
    payload["domain"] = "https://evil.example"
    ok, err = verify_login_payload(payload, "0x00")
    assert not ok
    assert err is not None
    assert "domain" in err


@pytest.mark.django_db
def test_billing_status_none(api_client: APIClient, wallet: str) -> None:
    token = sign_billing_jwt(wallet)
    res = api_client.get(
        "/api/billing/status",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "status": "none",
        "currentPeriodEnd": None,
        "cancelAtPeriodEnd": False,
    }


@pytest.mark.django_db
def test_billing_status_from_db(api_client: APIClient, wallet: str) -> None:
    Customer.objects.create(wallet_address=wallet, stripe_customer_id="cus_test")
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id="cus_test",
        stripe_subscription_id="sub_test",
        status="active",
        current_period_end=PERIOD_END,
        cancel_at_period_end=False,
        updated_at=1,
    )
    token = sign_billing_jwt(wallet)
    with mock.patch(
        "permapress_api.billing.services.pull_subscription_from_stripe",
        return_value=Subscription.objects.get(pk=wallet),
    ):
        res = api_client.get(
            "/api/billing/status",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["status"] == "active"
    assert res.json()["currentPeriodEnd"] == PERIOD_END


@pytest.mark.django_db
def test_stripe_webhook_idempotent(settings) -> None:
    client = Client()
    event = {
        "id": "evt_test_1",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": "sub_x", "customer": "cus_x", "status": "active"}},
    }

    with (
        mock.patch("stripe.Webhook.construct_event", return_value=event),
        mock.patch("permapress_api.billing.services.handle_stripe_event") as handle,
    ):
        first = client.post(
            "/api/webhooks/stripe",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=abc",
        )
        second = client.post(
            "/api/webhooks/stripe",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=abc",
        )

    assert first.status_code == status.HTTP_200_OK
    assert first.json() == {"received": True}
    assert second.status_code == status.HTTP_200_OK
    assert second.json() == {"received": True, "duplicate": True}
    assert handle.call_count == 1
    assert StripeEvent.objects.filter(pk="evt_test_1").exists()


@pytest.mark.django_db
def test_a_webhook_whose_handler_raises_is_handled_again_when_resent() -> None:
    event = {
        "id": "evt_test_1",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": "sub_x", "customer": "cus_x"}},
    }

    def deliver():
        return Client().post(
            "/api/webhooks/stripe",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=abc",
        )

    with (
        mock.patch("stripe.Webhook.construct_event", return_value=event),
        mock.patch(
            "permapress_api.billing.services.handle_stripe_event",
            side_effect=[RuntimeError("the chain is out"), None],
        ) as handle,
    ):
        failed = deliver()
        assert failed.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
        assert failed.json() == {"error": "Webhook handler failed"}
        assert not StripeEvent.objects.filter(pk="evt_test_1").exists()

        resent = deliver()

    assert resent.status_code == status.HTTP_200_OK
    assert resent.json() == {"received": True}
    assert handle.call_args_list == [mock.call(event), mock.call(event)]
    assert StripeEvent.objects.filter(pk="evt_test_1").exists()


@pytest.mark.django_db
def test_a_webhook_with_a_wrong_signature_is_400(settings) -> None:
    settings.STRIPE_WEBHOOK_SECRET_FILE = ""
    settings.STRIPE_WEBHOOK_SECRET = "whsec_test"  # noqa: S105 -- a made-up test value
    body = json.dumps(
        {
            "id": "evt_forged",
            "object": "event",
            "type": "charge.refunded",
            "data": {"object": {"id": "ch_1", "refunded": False}},
        },
    )
    stamp = int(time.time())
    # Signed as Stripe would, with another secret.
    signature = hmac.new(
        b"whsec_other",
        f"{stamp}.{body}".encode(),
        hashlib.sha256,
    ).hexdigest()

    with mock.patch(
        "permapress_api.billing.services.handle_stripe_event",
    ) as handle:
        res = Client().post(
            "/api/webhooks/stripe",
            data=body,
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE=f"t={stamp},v1={signature}",
        )

    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error"].startswith("Webhook signature:")
    handle.assert_not_called()
    assert not StripeEvent.objects.exists()


@pytest.mark.django_db
def test_checkout_requires_auth(api_client: APIClient) -> None:
    res = api_client.post(
        "/api/billing/checkout",
        {"successUrl": "https://x", "cancelUrl": "https://y"},
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
@pytest.mark.parametrize("body", ["[]", "null", '"text"'])
@pytest.mark.parametrize(
    ("path", "authed"),
    [
        ("/api/auth/login", False),
        ("/api/billing/checkout", True),
        ("/api/billing/portal", True),
    ],
)
def test_a_body_that_is_not_an_object_is_400(
    api_client: APIClient,
    wallet: str,
    path: str,
    authed: bool,  # noqa: FBT001
    body: str,
) -> None:
    if authed:
        api_client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    res = api_client.post(path, body, content_type="application/json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


# tests/sign_in_contract covers the portal's tokens and a missing returnUrl, and a login
# with neither field; test_siwe covers unreadable signatures.


def _portal(api_client: APIClient, wallet: str):
    return api_client.post(
        "/api/billing/portal",
        {"returnUrl": "https://app.test/settings"},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}",
    )


@pytest.mark.django_db
def test_portal_opens_for_the_wallets_customer(
    api_client: APIClient,
    wallet: str,
) -> None:
    Customer.objects.create(wallet_address=wallet, stripe_customer_id="cus_test")
    with mock.patch(
        "stripe.billing_portal.Session.create",
        return_value=SimpleNamespace(url="https://portal.test/s"),
    ) as create:
        res = _portal(api_client, wallet)
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"url": "https://portal.test/s"}
    create.assert_called_once_with(
        customer="cus_test",
        return_url="https://app.test/settings",
    )


@pytest.mark.django_db
def test_portal_without_a_customer_is_400(api_client: APIClient, wallet: str) -> None:
    with mock.patch("stripe.billing_portal.Session.create") as create:
        res = _portal(api_client, wallet)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "No billing customer for this wallet"}
    create.assert_not_called()


@pytest.mark.django_db
@pytest.mark.parametrize(
    "message",
    [
        "No such customer: 'cus_test'",
        "A similar object exists in live mode, but a test mode key was used.",
    ],
)
def test_portal_with_a_stale_customer_is_400_and_keeps_the_mapping(
    api_client: APIClient,
    wallet: str,
    message: str,
) -> None:
    """A key in the wrong mode says the same thing about a paying wallet's customer."""
    Customer.objects.create(wallet_address=wallet, stripe_customer_id="cus_test")
    with mock.patch(
        "stripe.billing_portal.Session.create",
        side_effect=stripe.InvalidRequestError(message, param="customer"),
    ):
        res = _portal(api_client, wallet)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "No billing customer for this wallet"}
    assert Customer.objects.get(pk=wallet).stripe_customer_id == "cus_test"


@pytest.mark.django_db
def test_portal_answers_json_when_stripe_fails(
    api_client: APIClient,
    wallet: str,
) -> None:
    Customer.objects.create(wallet_address=wallet, stripe_customer_id="cus_test")
    with mock.patch(
        "stripe.billing_portal.Session.create",
        side_effect=stripe.APIConnectionError("Stripe is down"),
    ):
        res = _portal(api_client, wallet)
    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert res.json() == {
        "error": "Couldn't open the billing portal. Try again in a few minutes.",
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("body", "error"),
    [
        ({"payload": {"address": "0x1"}}, "Missing payload or signature"),
        ({"signature": "0x00"}, "Missing payload or signature"),
        ({"payload": "text", "signature": "0x00"}, "Invalid JSON"),
        ({"payload": ["a"], "signature": "0x00"}, "Invalid JSON"),
    ],
)
def test_login_refuses_a_malformed_body(
    api_client: APIClient,
    body: dict,
    error: str,
) -> None:
    res = api_client.post("/api/auth/login", body, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": error}


@pytest.mark.django_db
def test_login_refuses_another_wallets_signature(api_client: APIClient) -> None:
    payload = generate_login_payload(normalize_wallet(Account.create().address))
    message = encode_defunct(text=create_login_message(payload))
    signed = Account.create().sign_message(message)
    res = api_client.post(
        "/api/auth/login",
        {"payload": payload, "signature": signed.signature.to_0x_hex()},
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert "token" not in res.json()


@pytest.mark.django_db
@pytest.mark.parametrize("payload", [{"address": "not a wallet"}, {"nonce": "1"}])
def test_login_refuses_an_invalid_address(api_client: APIClient, payload: dict) -> None:
    # The signature check refuses these first; the view must not depend on that.
    with mock.patch(
        "permapress_api.billing.views.verify_login_payload",
        return_value=(True, None),
    ):
        res = api_client.post(
            "/api/auth/login",
            {"payload": payload, "signature": "0x00"},
            format="json",
        )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "Invalid address"}


@pytest.mark.parametrize(
    "message",
    [
        "Invalid API Key provided: rk_test_****",
        "The provided key does not have the required permission for this endpoint",
    ],
)
def test_a_rejected_stripe_key_says_which_setting(message: str) -> None:
    text = friendly_checkout_error(Exception(message), "STRIPE_PRICE_ID")
    assert "STRIPE_API_KEY" in text
    assert "STRIPE_PRICE_ID" in text


def test_any_other_checkout_failure_keeps_its_words() -> None:
    message = "Your card was declined."
    text = friendly_checkout_error(Exception(message), "STRIPE_PRICE_ID")
    assert text == message
