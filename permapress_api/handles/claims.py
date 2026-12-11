"""Claims and retires the Stripe webhook makes: a bought handle (permapress 0303)."""

from __future__ import annotations

import logging

from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone

from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.models import Handle

logger = logging.getLogger(__name__)


def claim_bought(wallet: str, handle: str, seed_uid: str, payment_intent: str) -> bool:
    """
    Claim ``handle`` for ``wallet`` once its payment succeeds, if it is still free and
    the page still checks out. Nothing held it during Checkout, so a miss is expected:
    the caller refunds. A retried event for the same payment finds its handle and
    answers True again.
    """
    if Handle.objects.filter(payment_intent=payment_intent).exists():
        return True
    answer = rules.check(handle)
    if answer.answer != "available":
        logger.info("handles: bought claim of %s missed: %s", handle, answer.answer)
        return False
    # A chain outage raises ChainUnavailableError: the webhook answers 500 and Stripe
    # sends the event again, rather than refunding a page that may be fine.
    try:
        target = chain.check_target(wallet, seed_uid)
    except chain.TargetRefusedError:
        logger.info("handles: bought claim of %s missed: target", handle, exc_info=True)
        return False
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
        return False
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
