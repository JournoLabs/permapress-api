"""Buying a handle (permapress 0303): Checkout, the webhook claim, refunds, retire."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

import pytest
import stripe
from django.db import connection
from django.db import transaction
from django.utils import timezone
from rest_framework import status

from permapress_api.billing import services
from permapress_api.billing.models import Subscription
from permapress_api.billing.views import capabilities
from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.claims import claim_bought
from permapress_api.handles.models import Handle
from permapress_api.handles.tests.conftest import STRANGER
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import uid

pytestmark = pytest.mark.django_db

HANDLE_PRICE = "price_handle"
PERIOD_END = 2_000_000_000


@pytest.fixture
def priced(settings) -> None:
    settings.STRIPE_API_KEY = "rk_test_x"
    settings.STRIPE_PRICE_ID = "price_premium"
    settings.STRIPE_HANDLE_PRICE_ID = HANDLE_PRICE


@pytest.fixture
def pages(fake_chain):
    for n in range(1, 5):
        fake_chain.attest(uid(n))
    return fake_chain


def _buy(client, handle: str = "kaxline", n: int = 1):
    return client.post(
        "/api/billing/checkout",
        {
            "purchase": "handle",
            "handle": handle,
            "seedUid": uid(n),
            "successUrl": "https://app.test/ok",
            "cancelUrl": "https://app.test/no",
        },
        format="json",
    )


# --- Checkout ---------------------------------------------------------------------


def test_buying_opens_a_payment_checkout(client, priced, pages) -> None:
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch(
            "stripe.checkout.Session.create",
            return_value=SimpleNamespace(url="https://checkout.test/s"),
        ) as create,
    ):
        res = _buy(client, "KaxLine")
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"url": "https://checkout.test/s"}
    kw = create.call_args.kwargs
    assert kw["mode"] == "payment"
    assert kw["line_items"] == [{"price": HANDLE_PRICE, "quantity": 1}]
    meta = {
        "wallet_address": WALLET,
        "purchase": "handle",
        "handle": "kaxline",
        "seed_uid": uid(1),
    }
    assert kw["metadata"] == meta
    assert kw["payment_intent_data"] == {"metadata": meta}
    assert kw["allowed_payment_method_types"] == ["card"]
    assert "payment_method_types" not in kw


def test_buying_needs_no_premium(client, priced, pages) -> None:
    assert not Subscription.objects.exists()
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch(
            "stripe.checkout.Session.create",
            return_value=SimpleNamespace(url="https://checkout.test/s"),
        ),
    ):
        assert _buy(client).status_code == status.HTTP_200_OK


def test_buying_a_taken_handle_opens_no_checkout(client, priced, pages) -> None:
    Handle.objects.create(
        handle="kaxline",
        wallet_address=STRANGER,
        seed_uid=uid(2),
        schema="publication",
    )
    with mock.patch("stripe.checkout.Session.create") as create:
        res = _buy(client)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "taken"
    create.assert_not_called()


def test_buying_checks_the_page_first(client, priced, fake_chain) -> None:
    fake_chain.attest(uid(1), attester=STRANGER)
    with mock.patch("stripe.checkout.Session.create") as create:
        res = _buy(client)
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    create.assert_not_called()


# Unset, or a Product id where a Price id belongs.
PRICE_UNUSABLE = pytest.mark.parametrize("unusable", ["", "prod_handle"])


@PRICE_UNUSABLE
def test_buying_without_a_price_is_refused(
    client,
    priced,
    pages,
    settings,
    unusable,
) -> None:
    settings.STRIPE_HANDLE_PRICE_ID = unusable
    with mock.patch("stripe.checkout.Session.create") as create:
        res = _buy(client)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "Handles can't be bought here."}
    create.assert_not_called()


def test_a_bad_handle_price_names_its_own_setting(client, priced, pages) -> None:
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch(
            "stripe.checkout.Session.create",
            side_effect=stripe.InvalidRequestError(
                "No such price: 'price_handle'",
                "price",
            ),
        ),
    ):
        res = _buy(client)
    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    error = res.json()["error"]
    assert error.startswith("STRIPE_HANDLE_PRICE_ID must be a Price id")
    assert "STRIPE_PRICE_ID" not in error.replace("STRIPE_HANDLE_PRICE_ID", "")


def test_a_bad_premium_price_names_stripe_price_id(client, priced) -> None:
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch(
            "stripe.checkout.Session.create",
            side_effect=stripe.InvalidRequestError(
                "No such price: 'price_premium'",
                "price",
            ),
        ),
    ):
        res = client.post(
            "/api/billing/checkout",
            {"successUrl": "https://app.test/ok", "cancelUrl": "https://app.test/no"},
            format="json",
        )
    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert res.json()["error"].startswith("STRIPE_PRICE_ID must be a Price id")


def test_a_session_without_a_url_is_500(client, priced, pages) -> None:
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch(
            "stripe.checkout.Session.create",
            return_value=SimpleNamespace(url=None),
        ),
    ):
        res = _buy(client)
    assert res.status_code == status.HTTP_500_INTERNAL_SERVER_ERROR
    assert res.json() == {"error": "Stripe did not return a session URL"}


def test_buying_with_the_flag_off_is_404(client, priced, pages, handles_off) -> None:
    assert _buy(client).status_code == status.HTTP_404_NOT_FOUND


def test_subscribing_carries_no_handle(priced) -> None:
    with (
        mock.patch.object(services, "get_customer_id", return_value="cus_1"),
        mock.patch("stripe.checkout.Session.create") as create,
    ):
        services.create_checkout_session(
            wallet=WALLET,
            success_url="https://app.test/ok",
            cancel_url="https://app.test/no",
        )
    kw = create.call_args.kwargs
    assert kw["mode"] == "subscription"
    assert kw["metadata"] == {"wallet_address": WALLET}


@PRICE_UNUSABLE
def test_capability_follows_the_price(handles_on, priced, settings, unusable) -> None:
    assert "handles.buy" in capabilities()
    settings.STRIPE_HANDLE_PRICE_ID = unusable
    assert "handles.buy" not in capabilities()


@PRICE_UNUSABLE
def test_the_list_says_whether_handles_can_be_bought(
    client,
    priced,
    settings,
    unusable,
) -> None:
    assert client.get("/api/handles").json()["purchaseAvailable"] is True
    settings.STRIPE_HANDLE_PRICE_ID = unusable
    assert client.get("/api/handles").json()["purchaseAvailable"] is False


# --- the webhook ------------------------------------------------------------------


def _paid(handle: str = "kaxline", seed_uid: str = uid(1), pi: str = "pi_1") -> dict:
    return {
        "id": "evt_1",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "mode": "payment",
                "payment_status": "paid",
                "payment_intent": pi,
                "customer": "cus_1",
                "client_reference_id": WALLET,
                "metadata": {
                    "wallet_address": WALLET,
                    "purchase": "handle",
                    "handle": handle,
                    "seed_uid": seed_uid,
                },
            },
        },
    }


def _charge(*, refunded: int = 0, disputed: bool = False) -> dict:
    return {"latest_charge": {"amount_refunded": refunded, "disputed": disputed}}


def _webhook(event: dict, charge: dict | None = None):
    with (
        mock.patch("stripe.Refund.create") as refund,
        mock.patch("stripe.PaymentIntent.retrieve", return_value=charge or _charge()),
    ):
        services.handle_stripe_event(event)  # type: ignore[arg-type]
    return refund


def test_payment_claims_the_handle(handles_on, pages) -> None:
    refund = _webhook(_paid())
    row = Handle.objects.get(handle="kaxline")
    assert (row.wallet_address, row.kind, row.seed_uid) == (WALLET, "bought", uid(1))
    assert row.payment_intent == "pi_1"
    refund.assert_not_called()


def test_a_handle_claimed_first_is_refunded(handles_on, pages) -> None:
    Handle.objects.create(
        handle="kaxline",
        wallet_address=STRANGER,
        seed_uid=uid(2),
        schema="publication",
    )
    refund = _webhook(_paid())
    assert Handle.objects.get(handle="kaxline").wallet_address == STRANGER
    refund.assert_called_once()
    kw = refund.call_args.kwargs
    assert kw["payment_intent"] == "pi_1"
    assert kw["idempotency_key"] == "handle-refund-pi_1"


def test_a_page_that_isnt_yours_any_more_is_refunded(handles_on, fake_chain) -> None:
    fake_chain.attest(uid(1), revoked_at=1_700_000_100)
    refund = _webhook(_paid())
    assert not Handle.objects.exists()
    refund.assert_called_once()


def test_a_payment_refunded_before_its_claim_claims_nothing(handles_on, pages) -> None:
    refund = _webhook(_paid(), _charge(refunded=1000))
    assert not Handle.objects.exists()
    refund.assert_not_called()


def test_a_disputed_payment_claims_nothing(handles_on, pages) -> None:
    _webhook(_paid(), _charge(disputed=True))
    assert not Handle.objects.exists()


def test_a_refund_already_made_is_not_an_error(handles_on, pages) -> None:
    Handle.objects.create(
        handle="kaxline",
        wallet_address=STRANGER,
        seed_uid=uid(2),
        schema="publication",
    )
    done = stripe.InvalidRequestError(
        "Charge has already been refunded.",
        param=None,
        code="charge_already_refunded",
    )
    with (
        mock.patch("stripe.Refund.create", side_effect=done),
        mock.patch("stripe.PaymentIntent.retrieve", return_value=_charge()),
    ):
        services.handle_stripe_event(_paid())  # type: ignore[arg-type]


def test_an_unpaid_session_claims_nothing(handles_on, pages) -> None:
    event = _paid()
    event["data"]["object"]["payment_status"] = "unpaid"
    refund = _webhook(event)
    assert not Handle.objects.exists()
    refund.assert_not_called()


def test_a_repeated_payment_claims_once(handles_on, pages) -> None:
    assert claim_bought(WALLET, "kaxline", uid(1), "pi_1") is True
    # Stripe retries; the handle is already this payment's.
    assert claim_bought(WALLET, "kaxline", uid(1), "pi_1") is True
    assert Handle.objects.count() == 1


# Two deliveries of one payment's event can overlap. Each test has the other delivery
# claim the handle at one step of this one, which must not refund that payment.


def _then_claimed(real, *, pi: str = "pi_1", before: bool = False):
    """``real``, with another delivery's claim landing before or after it answers."""

    def step(*args):
        if before:
            _bought(payment_intent=pi)
            return real(*args)
        answer = real(*args)
        _bought(payment_intent=pi)
        return answer

    return step


def test_a_claim_landing_before_the_row_is_made_is_not_refunded(
    handles_on,
    pages,
) -> None:
    with mock.patch.object(chain, "check_target", _then_claimed(chain.check_target)):
        refund = _webhook(_paid())
    refund.assert_not_called()
    assert Handle.objects.get().payment_intent == "pi_1"


def test_a_claim_landing_before_the_handle_check_is_not_refunded(
    handles_on,
    pages,
) -> None:
    with mock.patch.object(rules, "check", _then_claimed(rules.check, before=True)):
        refund = _webhook(_paid())
    refund.assert_not_called()
    assert Handle.objects.get().retired_at is None


def test_a_claim_landing_before_the_page_is_refused_is_not_refunded(
    handles_on,
    fake_chain,
) -> None:
    # The page was unpublished between the two deliveries' chain reads.
    fake_chain.attest(uid(1), revoked_at=1_700_000_100)
    claimed = _then_claimed(chain.check_target, before=True)
    with mock.patch.object(chain, "check_target", claimed):
        refund = _webhook(_paid())
    refund.assert_not_called()
    assert Handle.objects.get().retired_at is None


def test_another_payments_claim_landing_first_is_still_refunded(
    handles_on,
    pages,
) -> None:
    claimed = _then_claimed(chain.check_target, pi="pi_2")
    with mock.patch.object(chain, "check_target", claimed):
        refund = _webhook(_paid())
    refund.assert_called_once()
    assert Handle.objects.get().payment_intent == "pi_2"


def _another_connection_waits() -> bool:
    with connection.cursor() as cursor:
        # A transaction keeps its first reading of the activity until this.
        cursor.execute("SELECT pg_stat_clear_snapshot()")
        cursor.execute(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity"
            " WHERE datname = current_database() AND wait_event_type = 'Lock')",
        )
        return cursor.fetchone()[0]


@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="SQLite has no advisory lock. To run it on Postgres: just test-postgres",
)
@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("unpublished", [False, True], ids=["page_up", "page_gone"])
def test_a_second_delivery_waits_for_the_first(handles_on, pages, unpublished) -> None:
    """The first delivery has claimed but not committed when the second arrives."""
    # Checkout saves the customer, so its row isn't what the second waits for.
    services.set_customer_mapping(WALLET, "cus_1")
    claimed = threading.Event()
    second_done = threading.Event()

    def first() -> None:
        try:
            with transaction.atomic():
                services.handle_stripe_event(_paid())  # type: ignore[arg-type]
                if unpublished:
                    pages.attest(uid(1), revoked_at=1_700_000_100)
                claimed.set()
                # Commit once the second is waiting for this one, or has finished.
                deadline = time.monotonic() + 30
                while not (second_done.is_set() or _another_connection_waits()):
                    assert time.monotonic() < deadline
                    time.sleep(0.02)
        finally:
            claimed.set()
            connection.close()

    def second() -> None:
        try:
            claimed.wait(timeout=30)
            with transaction.atomic():
                services.handle_stripe_event(_paid())  # type: ignore[arg-type]
        finally:
            second_done.set()
            connection.close()

    with (
        mock.patch("stripe.Refund.create") as refund,
        mock.patch("stripe.PaymentIntent.retrieve", return_value=_charge()),
        ThreadPoolExecutor(2) as pool,
    ):
        for delivery in [pool.submit(first), pool.submit(second)]:
            delivery.result(timeout=60)

    refund.assert_not_called()
    assert Handle.objects.get().payment_intent == "pi_1"


def _refunded(pi: str = "pi_1", *, full: bool = True) -> dict:
    return {
        "id": "evt_2",
        "type": "charge.refunded",
        "data": {"object": {"payment_intent": pi, "refunded": full}},
    }


def _dispute(pi: str = "pi_1", outcome: str = "lost") -> dict:
    return {
        "id": "evt_3",
        "type": "charge.dispute.closed",
        "data": {"object": {"payment_intent": pi, "status": outcome}},
    }


def _bought(**kw) -> Handle:
    return Handle.objects.create(
        handle=kw.pop("handle", "kaxline"),
        wallet_address=WALLET,
        seed_uid=uid(1),
        schema="publication",
        kind="bought",
        payment_intent=kw.pop("payment_intent", "pi_1"),
        **kw,
    )


def test_a_refund_retires_the_handle(handles_on) -> None:
    _bought()
    _webhook(_refunded())
    assert Handle.objects.get(pk="kaxline").retired_at is not None


def test_a_partial_refund_retires_nothing(handles_on) -> None:
    _bought()
    _webhook(_refunded(full=False))
    assert Handle.objects.get(pk="kaxline").retired_at is None


def test_a_lost_dispute_retires_the_handle(handles_on) -> None:
    _bought()
    _webhook(_dispute())
    assert Handle.objects.get(pk="kaxline").retired_at is not None


def test_a_won_dispute_retires_nothing(handles_on) -> None:
    _bought()
    _webhook(_dispute(outcome="won"))
    assert Handle.objects.get(pk="kaxline").retired_at is None


def test_a_refund_keeps_an_earlier_retire_date(handles_on) -> None:
    earlier = timezone.now() - timedelta(days=30)
    _bought(retired_at=earlier)
    _webhook(_refunded())
    assert Handle.objects.get(pk="kaxline").retired_at == earlier


# --- retire -----------------------------------------------------------------------


def test_any_handle_can_be_retired(client) -> None:
    Handle.objects.create(
        handle="kaxline",
        wallet_address=WALLET,
        seed_uid=uid(1),
        schema="publication",
    )
    res = client.post("/api/handles/kaxline/retire")
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["retiredAt"] is not None


def test_retire_needs_no_premium(client) -> None:
    _bought()
    assert not Subscription.objects.exists()
    assert client.post("/api/handles/kaxline/retire").status_code == status.HTTP_200_OK


def test_retiring_twice_is_409(client) -> None:
    _bought(retired_at=timezone.now())
    res = client.post("/api/handles/kaxline/retire")
    assert res.status_code == status.HTTP_409_CONFLICT


# --- the Premium item by price ----------------------------------------------------


def test_period_end_read_from_the_premium_item(settings) -> None:
    settings.STRIPE_PRICE_ID = "price_premium"
    sub = {
        "id": "sub_1",
        "status": "active",
        "cancel_at_period_end": False,
        "items": {
            "data": [
                {"id": "si_o", "price": {"id": "price_other"}, "current_period_end": 1},
                {
                    "id": "si_p",
                    "price": {"id": "price_premium"},
                    "current_period_end": PERIOD_END,
                },
            ],
        },
    }
    services.apply_subscription_to_db(WALLET, "cus_1", _Sub(sub))  # type: ignore[arg-type]
    assert Subscription.objects.get(pk=WALLET).current_period_end == PERIOD_END


class _Sub(dict):
    """A Stripe subscription as a dict with the attributes the sync reads."""

    @property
    def id(self) -> str:
        return self["id"]

    @property
    def status(self) -> str:
        return self["status"]


def test_a_chain_outage_is_retried_not_refunded(handles_on, fake_chain) -> None:
    fake_chain.down = True
    with (
        mock.patch("stripe.Refund.create") as refund,
        mock.patch("stripe.PaymentIntent.retrieve", return_value=_charge()),
        pytest.raises(chain.ChainUnavailableError),
    ):
        services.handle_stripe_event(_paid())  # type: ignore[arg-type]
    refund.assert_not_called()
    assert not Handle.objects.exists()
