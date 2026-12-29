# ruff: noqa: RUF001 -- the reasons are shown to the reader with the app's typography
"""Buying a handle (permapress 0303): the checks before Checkout, the webhook steps.

billing's checkout view and Stripe webhook call into this module; it imports nothing
from billing's views or services.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

import stripe
from django.conf import settings
from django.db import transaction
from rest_framework import status
from rest_framework.response import Response

from permapress_api.billing.siwe import normalize_wallet_safe
from permapress_api.billing.stripe_objects import event_object_dict
from permapress_api.billing.stripe_objects import object_id
from permapress_api.billing.stripe_objects import price_configured
from permapress_api.billing.stripe_objects import stripe_client
from permapress_api.billing.stripe_objects import stripe_field
from permapress_api.features import feature_on
from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.claims import claim_bought
from permapress_api.handles.claims import lock_payment
from permapress_api.handles.claims import retire_for_payment

logger = logging.getLogger(__name__)

# Checkout metadata naming what a one-time payment buys.
PURCHASE_HANDLE = "handle"

CHAIN_UNAVAILABLE = "Couldn’t check that page just now. Try again."


def error(code: str, reason: str, http_status: int) -> Response:
    return Response({"error": code, "reason": reason}, status=http_status)


def handles_off_for(wallet: str) -> Response | None:
    """404 when handles aren't on for ``wallet`` here (0305)."""
    if feature_on("handles", wallet):
        return None
    return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)


def purchase_available() -> bool:
    return price_configured(settings.STRIPE_HANDLE_PRICE_ID)


def check_target(
    wallet: str,
    seed_uid: object,
) -> tuple[chain.Target | None, Response | None]:
    if not isinstance(seed_uid, str):
        return None, error(
            "target",
            chain.NOT_FOUND,
            status.HTTP_422_UNPROCESSABLE_ENTITY,
        )
    try:
        return chain.check_target(wallet, seed_uid), None
    except chain.TargetRefusedError as e:
        return None, error("target", e.reason, status.HTTP_422_UNPROCESSABLE_ENTITY)
    except chain.ChainUnavailableError:
        logger.warning("handles: chain read failed for %s", seed_uid, exc_info=True)
        return None, error(
            "chain_unavailable",
            CHAIN_UNAVAILABLE,
            status.HTTP_503_SERVICE_UNAVAILABLE,
        )


def free_handle(raw: object) -> tuple[str | None, Response | None]:
    """The normalized handle when it can be claimed, else the answer saying why."""
    if not isinstance(raw, str):
        return None, Response(
            {"error": "Missing handle"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    answer = rules.check(raw)
    if answer.answer == "taken":
        return None, error("taken", rules.TAKEN, status.HTTP_409_CONFLICT)
    if answer.answer != "available":
        assert answer.reason is not None
        return None, error(answer.answer, answer.reason, status.HTTP_400_BAD_REQUEST)
    return answer.handle, None


def check_purchase(
    wallet: str,
    raw: object,
    seed_uid: object,
) -> tuple[str | None, Response | None]:
    """
    What buying checks before it opens Checkout: the handle is free and the page is
    the wallet's. The webhook checks both again when the payment lands.
    """
    handle, err = free_handle(raw)
    if err:
        return None, err
    target, err = check_target(wallet, seed_uid)
    if err:
        return None, err
    assert target is not None
    return handle, None


@dataclass(frozen=True)
class BoughtHandle:
    """A paid Checkout session for a handle, as the webhook read it."""

    wallet: str
    payment_intent: str
    customer_id: str | None
    handle: object
    seed_uid: object


def bought_handle(obj: dict[str, Any]) -> BoughtHandle | None:
    """The handle a completed one-time payment bought, or None if it bought none."""
    metadata = obj.get("metadata") or {}
    if not isinstance(metadata, dict):
        metadata = event_object_dict(metadata)
    if metadata.get("purchase") != PURCHASE_HANDLE:
        return None
    if obj.get("payment_status") != "paid":
        return None
    payment_intent = object_id(obj.get("payment_intent"))
    wallet = normalize_wallet_safe(
        obj.get("client_reference_id") or metadata.get("wallet_address") or "",
    )
    if not (payment_intent and wallet):
        logger.error(
            "handle payment without a wallet or PaymentIntent: %s",
            obj.get("id"),
        )
        return None
    return BoughtHandle(
        wallet=wallet,
        payment_intent=payment_intent,
        customer_id=object_id(obj.get("customer")),
        handle=metadata.get("handle"),
        seed_uid=metadata.get("seed_uid"),
    )


@transaction.atomic
def claim_or_refund(bought: BoughtHandle) -> None:
    """
    Claim the bought handle, or refund the payment in full. Deliveries of one payment
    go one at a time: the second starts once the first's transaction has ended.
    """
    lock_payment(bought.payment_intent)
    if _payment_taken_back(bought.payment_intent):
        # Refunded or disputed before this event landed (a retry after an outage):
        # claiming now would hold a handle nobody paid for.
        logger.info(
            "handle payment %s was taken back before its claim",
            bought.payment_intent,
        )
        return
    claimed = (
        isinstance(bought.handle, str)
        and isinstance(bought.seed_uid, str)
        and claim_bought(
            bought.wallet,
            bought.handle,
            bought.seed_uid,
            bought.payment_intent,
        )
    )
    if not claimed:
        # Claimed first, or the page no longer checks out: nothing was bought.
        _refund_payment(bought.payment_intent, bought.handle)


def _payment_taken_back(payment_intent: str) -> bool:
    """Whether the payment's charge has any refund or a dispute."""
    pi = stripe_client().PaymentIntent.retrieve(
        payment_intent,
        expand=["latest_charge"],
    )
    charge = stripe_field(pi, "latest_charge")
    if charge is None or isinstance(charge, str):
        return False
    refunded = stripe_field(charge, "amount_refunded", default=0) or 0
    return refunded > 0 or bool(stripe_field(charge, "disputed", default=False))


def _refund_payment(payment_intent: str, handle: object) -> None:
    try:
        stripe_client().Refund.create(
            payment_intent=payment_intent,
            metadata={"reason": "handle_unavailable", "handle": str(handle)},
            idempotency_key=f"handle-refund-{payment_intent}",
        )
    except stripe.InvalidRequestError as e:
        # A late retry, past Stripe's day of idempotency keys: already done.
        if getattr(e, "code", None) != "charge_already_refunded":
            raise


def retire_bought(raw_payment_intent: object) -> None:
    """Retire the handle a fully refunded or lost-dispute payment bought."""
    payment_intent = object_id(raw_payment_intent)
    if not payment_intent:
        return
    retire_for_payment(payment_intent)
