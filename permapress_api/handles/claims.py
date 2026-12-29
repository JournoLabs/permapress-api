"""Claims and retires the Stripe webhook makes: a bought handle (permapress 0303)."""

from __future__ import annotations

import logging

from django.db import IntegrityError
from django.db import connection
from django.db import transaction
from django.utils import timezone

from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.models import Handle

logger = logging.getLogger(__name__)

# The first of the lock's two keys, so no other code's locks share its numbers.
PAYMENT_LOCK = 303


def lock_payment(payment_intent: str) -> None:
    """
    Wait for any other delivery of this payment's event to commit, so its claim or
    refund can be read. Held until this transaction ends; call it inside one.
    """
    # SQLite, which most tests run on, has no advisory locks.
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(%s, hashtext(%s))",
            [PAYMENT_LOCK, payment_intent],
        )


def _claimed_by(payment_intent: str) -> bool:
    """Whether this payment already has its handle."""
    return Handle.objects.filter(payment_intent=payment_intent).exists()


def claim_bought(wallet: str, handle: str, seed_uid: str, payment_intent: str) -> bool:
    """
    Claim ``handle`` for ``wallet`` once its payment succeeds, if it is still free and
    the page still checks out. Nothing held it during Checkout, so a miss is expected:
    the caller refunds. A retried event for the same payment finds its handle and
    answers True again. Every miss looks once more for this payment's handle, so a
    caller without ``lock_payment`` still sees one another delivery committed.
    """
    if _claimed_by(payment_intent):
        return True
    answer = rules.check(handle)
    if answer.answer != "available":
        logger.info("handles: bought claim of %s missed: %s", handle, answer.answer)
        return _claimed_by(payment_intent)
    # A chain outage raises ChainUnavailableError: the webhook answers 500 and Stripe
    # sends the event again, rather than refunding a page that may be fine.
    try:
        target = chain.check_target(wallet, seed_uid)
    except chain.TargetRefusedError:
        logger.info("handles: bought claim of %s missed: target", handle, exc_info=True)
        return _claimed_by(payment_intent)
    now = timezone.now()
    try:
        with transaction.atomic():
            Handle.objects.create(
                handle=answer.handle,
                wallet_address=wallet,
                seed_uid=target.seed_uid,
                schema=target.schema,
                kind="bought",
                payment_intent=payment_intent,
                claimed_at=now,
                pointed_at=now,
            )
    except IntegrityError:
        logger.info("handles: bought claim of %s missed: taken", handle)
        return _claimed_by(payment_intent)
    return True


def retire_for_payment(payment_intent: str) -> None:
    """
    A refunded or lost-dispute payment retires the handle it bought, with 0284's year
    of service. A handle already retired keeps its date.
    """
    Handle.objects.filter(
        payment_intent=payment_intent,
        retired_at__isnull=True,
    ).update(retired_at=timezone.now())
