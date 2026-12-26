"""Checkouts opened at once share one Stripe customer."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe

from permapress_api.billing import services
from permapress_api.billing.models import Customer

pytestmark = pytest.mark.django_db

WALLET = "0x0000000000000000000000000000000000000001"
OTHER_WALLET = "0x0000000000000000000000000000000000000002"
NOW = datetime(2026, 1, 1, 12, 5, tzinfo=UTC)


class FakeStripe:
    """Customers and Checkout sessions, replaying the answer to a key it has seen."""

    def __init__(self) -> None:
        self.answers: dict[str, SimpleNamespace] = {}
        self.made: list[str] = []
        self.unknown: set[str] = set()
        self.sessions: list[str] = []
        self.during_create = None

    def create_customer(self, *, idempotency_key=None, **params):
        if idempotency_key in self.answers:
            return self.answers[idempotency_key]
        customer = SimpleNamespace(id=f"cus_{len(self.made) + 1}")
        self.made.append(customer.id)
        if idempotency_key:
            self.answers[idempotency_key] = customer
        # Another request that arrives before this one has saved its customer.
        meanwhile, self.during_create = self.during_create, None
        if meanwhile:
            meanwhile()
        return customer

    def create_session(self, *, customer, **params):
        if customer in self.unknown:
            msg = f"No such customer: '{customer}'"
            raise stripe.InvalidRequestError(msg, param="customer")
        self.sessions.append(customer)
        return SimpleNamespace(url="https://checkout.test/s")


@pytest.fixture
def clock():
    with mock.patch.object(services.timezone, "now", return_value=NOW) as now:
        yield now


@pytest.fixture
def fake(clock):
    fake = FakeStripe()
    with (
        mock.patch("stripe.Customer.create", side_effect=fake.create_customer),
        mock.patch("stripe.checkout.Session.create", side_effect=fake.create_session),
    ):
        yield fake


def _checkout(wallet: str = WALLET) -> None:
    services._create_checkout(wallet, {})  # noqa: SLF001


def test_two_checkouts_at_once_share_a_customer(fake) -> None:
    fake.during_create = _checkout

    _checkout()

    assert fake.made == ["cus_1"]
    assert fake.sessions == ["cus_1", "cus_1"]
    assert Customer.objects.get(pk=WALLET).stripe_customer_id == "cus_1"


def test_two_checkouts_replacing_a_stale_customer_share_the_new_one(fake) -> None:
    services.set_customer_mapping(WALLET, "cus_stale")
    fake.unknown.add("cus_stale")
    fake.during_create = _checkout

    _checkout()

    assert fake.made == ["cus_1"]
    assert fake.sessions == ["cus_1", "cus_1"]


def test_a_customer_deleted_straight_after_it_was_made_is_replaced(fake) -> None:
    _checkout()
    fake.unknown.add("cus_1")

    _checkout()

    assert fake.sessions == ["cus_1", "cus_2"]
    assert Customer.objects.get(pk=WALLET).stripe_customer_id == "cus_2"


def test_each_wallet_gets_its_own_customer(fake) -> None:
    _checkout()
    _checkout(OTHER_WALLET)

    assert fake.sessions == ["cus_1", "cus_2"]


def test_a_failed_answer_is_not_replayed_for_long(fake, clock) -> None:
    """Stripe replays a 500 under its key for a day, so the key has to change."""
    with mock.patch("stripe.Customer.create", side_effect=stripe.APIError) as create:
        for wait in (timedelta(), timedelta(minutes=10)):
            clock.return_value = NOW + wait
            with pytest.raises(stripe.APIError):
                _checkout()

    first, later = (c.kwargs["idempotency_key"] for c in create.call_args_list)
    assert first != later
