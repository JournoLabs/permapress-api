"""What counts as Premium: the Subscription statuses that grant it and that end it."""

from __future__ import annotations

from permapress_api.billing.models import Subscription

PREMIUM_STATUSES = frozenset({"active", "trialing"})
# A subscription that is over, not one Stripe is still retrying (`past_due`) (0222).
ENDED_STATUSES = frozenset({"canceled", "unpaid", "incomplete_expired"})


def wallet_is_premium(wallet: str) -> bool:
    try:
        sub = Subscription.objects.get(pk=wallet.lower())
    except Subscription.DoesNotExist:
        return False
    return sub.status in PREMIUM_STATUSES


def subscription_has_ended(wallet: str) -> bool:
    try:
        sub = Subscription.objects.get(pk=wallet.lower())
    except Subscription.DoesNotExist:
        return False
    return sub.status in ENDED_STATUSES
