"""The webhook and the status read choose a customer's subscription by one rule."""

from __future__ import annotations

from collections import defaultdict
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe
from django.test import Client
from rest_framework import status

from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.billing import services
from permapress_api.billing.models import Customer
from permapress_api.billing.models import StripeEvent
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

WALLET = "0x0000000000000000000000000000000000000001"
CUSTOMER_ID = "cus_test"
# A second Stripe customer whose metadata names the same wallet.
OTHER_CUSTOMER = "cus_other"
OLD = "sub_old"
NEW = "sub_new"


def _stripe_sub(sub_id: str, sub_status: str) -> stripe.Subscription:
    return stripe.Subscription.construct_from(
        {
            "id": sub_id,
            "status": sub_status,
            "current_period_end": 1_800_000_000,
            "cancel_at_period_end": False,
        },
        "sk_test",
    )


def _row(sub_id: str, sub_status: str) -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id=CUSTOMER_ID,
        stripe_subscription_id=sub_id,
        status=sub_status,
        updated_at=1,
    )


@pytest.fixture
def feed() -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid="pub-seed-uid",
        wallet_address=WALLET,
        feed_url="https://saltline.example/rss",
        enabled=True,
    )


@pytest.fixture
def held_by():
    """What Stripe holds for each customer, newest first as it lists them."""
    held: defaultdict[str, list[stripe.Subscription]] = defaultdict(list)
    customer = stripe.Customer.construct_from(
        {"id": CUSTOMER_ID, "metadata": {"wallet_address": WALLET}},
        "sk_test",
    )
    with (
        mock.patch("stripe.Customer.retrieve", return_value=customer),
        mock.patch(
            "stripe.Subscription.retrieve",
            side_effect=lambda sub_id: next(
                s for subs in held.values() for s in subs if s.id == sub_id
            ),
        ),
        mock.patch(
            "stripe.Subscription.list",
            side_effect=lambda **kwargs: SimpleNamespace(data=held[kwargs["customer"]]),
        ),
    ):
        yield held


@pytest.fixture
def subscriptions(held_by):
    return held_by[CUSTOMER_ID]


def _deliver(
    sub_id: str,
    event_type: str = "customer.subscription.updated",
    customer_id: str = CUSTOMER_ID,
):
    event = {
        "id": "evt_sub",
        "type": event_type,
        "data": {"object": {"id": sub_id, "customer": customer_id}},
    }
    with mock.patch("stripe.Webhook.construct_event", return_value=event):
        return Client().post(
            "/api/webhooks/stripe",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=abc",
        )


def test_cancelling_an_old_subscription_leaves_a_paid_wallet_alone(
    subscriptions,
    feed,
) -> None:
    _row(NEW, "active")
    subscriptions += [_stripe_sub(NEW, "active"), _stripe_sub(OLD, "canceled")]

    res = _deliver(OLD, "customer.subscription.deleted")

    assert res.status_code == status.HTTP_200_OK
    row = Subscription.objects.get(pk=WALLET)
    assert (row.stripe_subscription_id, row.status) == (NEW, "active")
    feed.refresh_from_db()
    assert feed.enabled is True


def test_an_old_past_due_subscription_does_not_hide_an_active_one(
    subscriptions,
) -> None:
    _row(NEW, "active")
    subscriptions += [_stripe_sub(NEW, "active"), _stripe_sub(OLD, "past_due")]

    _deliver(OLD)

    row = Subscription.objects.get(pk=WALLET)
    assert (row.stripe_subscription_id, row.status) == (NEW, "active")


def test_the_only_subscription_ending_turns_feeds_off(subscriptions, feed) -> None:
    _row(OLD, "active")
    subscriptions += [_stripe_sub(OLD, "canceled")]

    _deliver(OLD, "customer.subscription.deleted")

    assert Subscription.objects.get(pk=WALLET).status == "canceled"
    feed.refresh_from_db()
    assert feed.enabled is False
    assert feed.off_reason == "premium_ended"


def test_a_failed_list_answers_500_so_stripe_retries(subscriptions, feed) -> None:
    _row(OLD, "active")
    subscriptions += [_stripe_sub(OLD, "canceled")]

    with mock.patch(
        "stripe.Subscription.list",
        side_effect=stripe.APIConnectionError("Stripe is down"),
    ):
        res = _deliver(OLD, "customer.subscription.deleted")

    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not StripeEvent.objects.filter(pk="evt_sub").exists()
    assert Subscription.objects.get(pk=WALLET).status == "active"
    feed.refresh_from_db()
    assert feed.enabled is True


def test_an_empty_list_leaves_the_row_and_feeds_alone(subscriptions, feed) -> None:
    _row(OLD, "active")

    with mock.patch(
        "stripe.Subscription.retrieve",
        return_value=_stripe_sub(OLD, "canceled"),
    ):
        res = _deliver(OLD, "customer.subscription.deleted")

    assert res.status_code == status.HTTP_200_OK
    assert Subscription.objects.get(pk=WALLET).status == "active"
    feed.refresh_from_db()
    assert feed.enabled is True


@pytest.mark.parametrize(
    ("held", "chosen"),
    [
        ([(OLD, "canceled"), (NEW, "active")], NEW),
        ([(OLD, "past_due"), (NEW, "trialing")], NEW),
        ([(OLD, "canceled"), (NEW, "past_due")], NEW),
        ([(NEW, "canceled"), (OLD, "unpaid")], NEW),
    ],
)
def test_the_status_read_prefers_premium_then_past_due_then_newest(
    subscriptions,
    held,
    chosen,
) -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    subscriptions += [_stripe_sub(*s) for s in held]

    row = services.pull_subscription_from_stripe(WALLET)

    assert row is not None
    assert row.stripe_subscription_id == chosen


def test_the_status_read_keeps_the_row_when_stripe_fails(subscriptions) -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    _row(OLD, "active")

    with mock.patch(
        "stripe.Subscription.list",
        side_effect=stripe.APIConnectionError("Stripe is down"),
    ):
        row = services.pull_subscription_from_stripe(WALLET)

    assert row is not None
    assert row.status == "active"


def _deliver_checkout(sub_id: str, customer_id: str = CUSTOMER_ID):
    """Deliver the Checkout that bought ``sub_id``; the answer and the ops email."""
    event = {
        "id": "evt_checkout",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "subscription",
                "subscription": sub_id,
                "customer": customer_id,
                "client_reference_id": WALLET,
            },
        },
    }
    with (
        mock.patch("stripe.Webhook.construct_event", return_value=event),
        mock.patch.object(services.notify_subscription_started, "delay") as ops_email,
    ):
        res = Client().post(
            "/api/webhooks/stripe",
            data=b"{}",
            content_type="application/json",
            HTTP_STRIPE_SIGNATURE="t=1,v1=abc",
        )
    return res, ops_email


def test_a_first_checkout_gives_premium(subscriptions) -> None:
    subscriptions += [_stripe_sub(NEW, "active")]

    res, ops_email = _deliver_checkout(NEW)

    assert res.status_code == status.HTTP_200_OK
    row = Subscription.objects.get(pk=WALLET)
    assert (row.stripe_subscription_id, row.status) == (NEW, "active")
    assert Customer.objects.get(pk=WALLET).stripe_customer_id == CUSTOMER_ID
    ops_email.assert_called_once()


def test_a_late_checkout_event_leaves_a_newer_paid_subscription(
    subscriptions,
) -> None:
    _row(NEW, "active")
    subscriptions += [_stripe_sub(NEW, "active"), _stripe_sub(OLD, "canceled")]

    res, ops_email = _deliver_checkout(OLD)

    assert res.status_code == status.HTTP_200_OK
    row = Subscription.objects.get(pk=WALLET)
    assert (row.stripe_subscription_id, row.status) == (NEW, "active")
    # The email announces what was bought, as it stands now.
    ops_email.assert_called_once_with(
        wallet=WALLET,
        stripe_customer_id=CUSTOMER_ID,
        stripe_subscription_id=OLD,
        status="canceled",
    )


@pytest.mark.parametrize(
    ("bought_status", "listed"),
    [
        ("active", []),
        ("incomplete", []),
        # The list is behind and holds only the subscription this one replaces.
        ("active", [(OLD, "canceled")]),
    ],
)
def test_a_checkout_missing_from_the_list_still_gets_its_row(
    subscriptions,
    bought_status,
    listed,
) -> None:
    subscriptions += [_stripe_sub(*s) for s in listed]

    with mock.patch(
        "stripe.Subscription.retrieve",
        return_value=_stripe_sub(NEW, bought_status),
    ):
        res, _ = _deliver_checkout(NEW)

    assert res.status_code == status.HTTP_200_OK
    row = Subscription.objects.get(pk=WALLET)
    assert (row.stripe_subscription_id, row.status) == (NEW, bought_status)


@pytest.mark.parametrize("call", ["retrieve", "list"])
def test_a_stripe_error_during_checkout_answers_500_so_stripe_retries(
    subscriptions,
    call,
) -> None:
    subscriptions += [_stripe_sub(NEW, "active"), _stripe_sub(OLD, "canceled")]

    with mock.patch(
        f"stripe.Subscription.{call}",
        side_effect=stripe.APIConnectionError("Stripe is down"),
    ):
        res, ops_email = _deliver_checkout(OLD)

    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert not StripeEvent.objects.filter(pk="evt_checkout").exists()
    assert not Subscription.objects.filter(pk=WALLET).exists()
    ops_email.assert_not_called()


def _follows() -> tuple[str, str, str]:
    """The customer the wallet is mapped to, and its row's subscription and status."""
    row = Subscription.objects.get(pk=WALLET)
    mapped = Customer.objects.get(pk=WALLET).stripe_customer_id
    return mapped, row.stripe_subscription_id, row.status


@pytest.fixture
def paid_wallet(held_by):
    """A wallet mapped to CUSTOMER_ID, which pays for NEW."""
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    _row(NEW, "active")
    held_by[CUSTOMER_ID] += [_stripe_sub(NEW, "active")]


@pytest.mark.parametrize("other_status", ["canceled", "past_due", "active"])
def test_another_customers_event_leaves_a_paid_wallet_alone(
    held_by,
    paid_wallet,
    feed,
    other_status,
) -> None:
    held_by[OTHER_CUSTOMER] += [_stripe_sub(OLD, other_status)]

    res = _deliver(OLD, customer_id=OTHER_CUSTOMER)

    assert res.status_code == status.HTTP_200_OK
    assert _follows() == (CUSTOMER_ID, NEW, "active")
    feed.refresh_from_db()
    assert feed.enabled is True


@pytest.mark.parametrize("bought_status", ["canceled", "active"])
def test_another_customers_checkout_leaves_a_paid_wallet_alone(
    held_by,
    paid_wallet,
    bought_status,
) -> None:
    held_by[OTHER_CUSTOMER] += [_stripe_sub(OLD, bought_status)]

    _, ops_email = _deliver_checkout(OLD, OTHER_CUSTOMER)

    assert _follows() == (CUSTOMER_ID, NEW, "active")
    # Ops still hear about a second purchase, under the customer that made it.
    ops_email.assert_called_once_with(
        wallet=WALLET,
        stripe_customer_id=OTHER_CUSTOMER,
        stripe_subscription_id=OLD,
        status=bought_status,
    )


def _buy_handle(customer_id: str) -> None:
    event = {
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "payment_status": "paid",
                "payment_intent": "pi_1",
                "customer": customer_id,
                "client_reference_id": WALLET,
                "metadata": {"purchase": "handle"},
            },
        },
    }
    with mock.patch.object(services.purchase, "claim_or_refund") as claim:
        services.handle_stripe_event(event)  # type: ignore[arg-type]
    claim.assert_called_once()


def test_another_customers_handle_payment_leaves_a_paid_wallet_alone(
    held_by,
    paid_wallet,
) -> None:
    held_by[OTHER_CUSTOMER] += [_stripe_sub(OLD, "canceled")]

    _buy_handle(OTHER_CUSTOMER)
    services.pull_subscription_from_stripe(WALLET)

    assert _follows() == (CUSTOMER_ID, NEW, "active")


def test_a_first_handle_payment_maps_its_customer(held_by) -> None:
    _buy_handle(CUSTOMER_ID)

    assert Customer.objects.get(pk=WALLET).stripe_customer_id == CUSTOMER_ID


@pytest.mark.parametrize("deliver", [_deliver, _deliver_checkout])
@pytest.mark.parametrize("mapped_status", [None, "canceled", "past_due"])
def test_a_wallet_moves_to_the_customer_that_pays(
    held_by,
    deliver,
    mapped_status,
) -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    if mapped_status:
        held_by[CUSTOMER_ID] += [_stripe_sub(OLD, mapped_status)]
    held_by[OTHER_CUSTOMER] += [_stripe_sub(NEW, "active")]

    deliver(NEW, customer_id=OTHER_CUSTOMER)

    assert _follows() == (OTHER_CUSTOMER, NEW, "active")


def test_another_customer_ending_ends_premium_when_the_mapped_one_has_nothing(
    held_by,
    feed,
) -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    _row(OLD, "active")
    held_by[OTHER_CUSTOMER] += [_stripe_sub(OLD, "canceled")]

    _deliver(OLD, "customer.subscription.deleted", OTHER_CUSTOMER)

    assert Subscription.objects.get(pk=WALLET).status == "canceled"
    feed.refresh_from_db()
    assert feed.enabled is False


@pytest.mark.parametrize(
    ("error", "answer", "mapped"),
    [
        (
            stripe.InvalidRequestError("No such customer: 'cus_test'", "customer"),
            status.HTTP_200_OK,
            OTHER_CUSTOMER,
        ),
        (
            stripe.APIConnectionError("Stripe is down"),
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            CUSTOMER_ID,
        ),
    ],
)
def test_only_a_customer_stripe_does_not_know_is_replaced_on_an_error(
    held_by,
    error,
    answer,
    mapped,
) -> None:
    Customer.objects.create(wallet_address=WALLET, stripe_customer_id=CUSTOMER_ID)
    _row(OLD, "active")
    other = SimpleNamespace(data=[_stripe_sub(NEW, "active")])

    def listed(**kwargs):
        if kwargs["customer"] == CUSTOMER_ID:
            raise error
        return other

    with mock.patch("stripe.Subscription.list", side_effect=listed):
        res = _deliver(NEW, customer_id=OTHER_CUSTOMER)

    assert res.status_code == answer
    assert Customer.objects.get(pk=WALLET).stripe_customer_id == mapped
