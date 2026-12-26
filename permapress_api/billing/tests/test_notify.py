from __future__ import annotations

from types import SimpleNamespace
from unittest import mock

import pytest
import stripe

from permapress_api.billing.models import Customer
from permapress_api.billing.models import Subscription
from permapress_api.billing.services import handle_stripe_event
from permapress_api.billing.tasks import notify_subscription_started

WALLET = "0x0000000000000000000000000000000000000001"
CUSTOMER_ID = "cus_test"
SUB_ID = "sub_test"


@pytest.mark.django_db
def test_notify_subscription_started_mails_admins() -> None:
    with mock.patch("permapress_api.billing.tasks.mail_admins") as mail_admins:
        notify_subscription_started(
            wallet=WALLET,
            stripe_customer_id=CUSTOMER_ID,
            stripe_subscription_id=SUB_ID,
            status="active",
        )

    mail_admins.assert_called_once()
    kwargs = mail_admins.call_args.kwargs
    assert "active" in kwargs["subject"]
    assert WALLET in kwargs["message"]
    assert CUSTOMER_ID in kwargs["message"]
    assert SUB_ID in kwargs["message"]
    assert "active" in kwargs["message"]
    assert kwargs["fail_silently"] is False


@pytest.mark.django_db
def test_checkout_completed_enqueues_ops_email() -> None:
    event = {
        "id": "evt_checkout_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "subscription",
                "subscription": SUB_ID,
                "customer": CUSTOMER_ID,
                "client_reference_id": WALLET,
                "metadata": {"wallet_address": WALLET},
            },
        },
    }
    sub = SimpleNamespace(
        id=SUB_ID,
        status="active",
        current_period_end=1_700_000_000,
        cancel_at_period_end=False,
    )

    with (
        mock.patch("stripe.Subscription.retrieve", return_value=sub),
        mock.patch(
            "permapress_api.billing.services.notify_subscription_started.delay",
        ) as delay,
    ):
        handle_stripe_event(event)  # type: ignore[arg-type]

    delay.assert_called_once_with(
        wallet=WALLET,
        stripe_customer_id=CUSTOMER_ID,
        stripe_subscription_id=SUB_ID,
        status="active",
    )
    assert Customer.objects.filter(
        wallet_address=WALLET,
        stripe_customer_id=CUSTOMER_ID,
    ).exists()
    assert Subscription.objects.get(pk=WALLET).status == "active"


@pytest.mark.django_db
def test_subscription_updated_does_not_enqueue_ops_email() -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    event = {
        "id": "evt_sub_updated_1",
        "type": "customer.subscription.updated",
        "data": {
            "object": {
                "id": SUB_ID,
                "customer": CUSTOMER_ID,
                "status": "active",
                "current_period_end": 1_700_000_000,
                "cancel_at_period_end": False,
            },
        },
    }

    with (
        mock.patch(
            "permapress_api.billing.services.extract_wallet_from_customer",
            return_value=WALLET,
        ),
        # The webhook lists the customer's subscriptions rather than trust the event.
        mock.patch(
            "stripe.Subscription.list",
            return_value=SimpleNamespace(
                data=[
                    SimpleNamespace(
                        id=SUB_ID,
                        status="active",
                        current_period_end=1_700_000_000,
                        cancel_at_period_end=False,
                    ),
                ],
            ),
        ),
        mock.patch(
            "permapress_api.billing.services.notify_subscription_started.delay",
        ) as delay,
    ):
        handle_stripe_event(event)  # type: ignore[arg-type]

    delay.assert_not_called()
    assert Subscription.objects.get(pk=WALLET).status == "active"


@pytest.mark.django_db
def test_subscription_updated_reads_wallet_from_a_real_stripe_customer() -> None:
    # stripe.Customer.retrieve returns a StripeObject whose metadata is a
    # StripeObject too, and dict() on one raises TypeError (PERMAPRESS-API-6).
    customer = stripe.Customer.construct_from(
        {"id": CUSTOMER_ID, "metadata": {"wallet_address": WALLET}},
        "sk_test",
    )
    event = {
        "id": "evt_sub_updated_real_customer",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": SUB_ID, "customer": CUSTOMER_ID}},
    }

    with (
        mock.patch("stripe.Customer.retrieve", return_value=customer),
        mock.patch(
            "stripe.Subscription.list",
            return_value=SimpleNamespace(
                data=[
                    SimpleNamespace(
                        id=SUB_ID,
                        status="canceled",
                        current_period_end=1_700_000_000,
                        cancel_at_period_end=False,
                    ),
                ],
            ),
        ),
    ):
        handle_stripe_event(event)  # type: ignore[arg-type]

    assert Customer.objects.filter(
        wallet_address=WALLET,
        stripe_customer_id=CUSTOMER_ID,
    ).exists()
    assert Subscription.objects.get(pk=WALLET).status == "canceled"
