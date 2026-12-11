"""Stripe helpers and entitlement sync (parity with Bun billing-api)."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

import stripe
from django.conf import settings
from django.utils import timezone

from permapress_api.billing.entitlement import ENDED_STATUSES
from permapress_api.billing.entitlement import PREMIUM_STATUSES
from permapress_api.billing.models import Customer
from permapress_api.billing.models import StripeEvent
from permapress_api.billing.models import Subscription
from permapress_api.billing.siwe import normalize_wallet_safe
from permapress_api.billing.stripe_objects import event_object_dict
from permapress_api.billing.stripe_objects import stripe_field
from permapress_api.billing.tasks import notify_subscription_started
from permapress_api.handles import purchase

logger = logging.getLogger(__name__)

STALE_CUSTOMER_RE = re.compile(
    r"No such customer|similar object exists in (live|test) mode",
    re.IGNORECASE,
)

# The ids `grant_premium` writes. Never a real Stripe id, so no webhook or pull matches
# them.
DEV_GRANT_PREFIX = "dev_grant_"

# (mtime, secret) cache for STRIPE_WEBHOOK_SECRET_FILE — re-read on rotation.
_webhook_secret_cache: tuple[float, str] | None = None


def clear_webhook_secret_cache() -> None:
    """Reset file-secret cache (tests / listen restart)."""
    global _webhook_secret_cache  # noqa: PLW0603
    _webhook_secret_cache = None


def resolve_stripe_webhook_secret() -> str:
    """Prefer live stripe-listen file secret; else settings.STRIPE_WEBHOOK_SECRET."""
    global _webhook_secret_cache  # noqa: PLW0603
    path = settings.STRIPE_WEBHOOK_SECRET_FILE or ""
    if path:
        secret_path = Path(path)
        try:
            mtime = secret_path.stat().st_mtime
            if _webhook_secret_cache is not None and _webhook_secret_cache[0] == mtime:
                return _webhook_secret_cache[1]
            secret = secret_path.read_text(encoding="utf-8").strip()
            if secret:
                _webhook_secret_cache = (mtime, secret)
                return secret
        except OSError:
            pass
    return settings.STRIPE_WEBHOOK_SECRET


def configure_stripe() -> None:
    stripe.api_key = settings.STRIPE_API_KEY


def get_customer_id(wallet: str) -> str | None:
    try:
        return Customer.objects.get(wallet_address=wallet).stripe_customer_id
    except Customer.DoesNotExist:
        return None


def set_customer_mapping(wallet: str, stripe_customer_id: str) -> None:
    Customer.objects.update_or_create(
        wallet_address=wallet,
        defaults={"stripe_customer_id": stripe_customer_id},
    )


def clear_customer_mapping(wallet: str) -> None:
    Customer.objects.filter(wallet_address=wallet).delete()


def customer_email(wallet: str) -> str | None:
    """
    The address Checkout collected onto the wallet's Stripe customer. PermaPress
    keeps no other address, so this is where owner email goes (0221, 0222).
    """
    customer_id = get_customer_id(wallet.lower())
    if not customer_id:
        return None
    configure_stripe()
    try:
        customer = stripe.Customer.retrieve(customer_id)
    except stripe.StripeError:
        logger.exception("Could not read the Stripe customer for %s", wallet)
        return None
    email = stripe_field(customer, "email")
    return email.strip() if isinstance(email, str) and email.strip() else None


def upsert_subscription(  # noqa: PLR0913
    *,
    wallet: str,
    stripe_customer_id: str,
    stripe_subscription_id: str | None,
    status: str,
    current_period_end: int | None,
    cancel_at_period_end: bool,
) -> Subscription:
    defaults: dict[str, Any] = {
        "stripe_customer_id": stripe_customer_id,
        "stripe_subscription_id": stripe_subscription_id or "",
        "status": status,
        "current_period_end": current_period_end,
        "cancel_at_period_end": cancel_at_period_end,
        "updated_at": int(timezone.now().timestamp()),
    }
    sub, _ = Subscription.objects.update_or_create(
        wallet_address=wallet,
        defaults=defaults,
    )
    if status in PREMIUM_STATUSES:
        # Support access is made at the first active subscription and never
        # changed by billing again (0219).
        from permapress_api.auto_publish.support import (  # noqa: PLC0415
            create_support_access_if_missing,
        )

        create_support_access_if_missing(wallet)
    return sub


def get_subscription(wallet: str) -> Subscription | None:
    try:
        return Subscription.objects.get(wallet_address=wallet)
    except Subscription.DoesNotExist:
        return None


def was_event_processed(event_id: str) -> bool:
    return StripeEvent.objects.filter(pk=event_id).exists()


def mark_event_processed(event_id: str) -> None:
    StripeEvent.objects.get_or_create(pk=event_id)


def _subscription_items(sub: Any) -> list[Any]:
    items = stripe_field(sub, "items")
    data = stripe_field(items, "data") if items is not None else None
    return list(data or [])


def _item_price_id(item: Any) -> str | None:
    price = stripe_field(item, "price")
    if isinstance(price, str):
        return price
    price_id = stripe_field(price, "id")
    return price_id if isinstance(price_id, str) else None


def premium_item(sub: Any) -> Any:
    """The Premium item, by STRIPE_PRICE_ID; the first item when none matches."""
    items = _subscription_items(sub)
    price_id = settings.STRIPE_PRICE_ID
    return next(
        (i for i in items if price_id and _item_price_id(i) == price_id),
        items[0] if items else None,
    )


def apply_subscription_to_db(
    wallet: str,
    customer_id: str,
    sub: stripe.Subscription,
) -> None:
    # StripeObject missing fields raise; newer APIs omit the top-level period end and
    # keep it per item. Read the Premium item's, never whichever item is first.
    raw_end = stripe_field(sub, "current_period_end")
    if not isinstance(raw_end, int):
        item = premium_item(sub)
        raw_end = stripe_field(item, "current_period_end") if item is not None else None
    current_period_end = raw_end if isinstance(raw_end, int) else None
    cancel_raw = stripe_field(sub, "cancel_at_period_end", default=False)
    cancel_at = bool(cancel_raw)
    upsert_subscription(
        wallet=wallet,
        stripe_customer_id=customer_id,
        stripe_subscription_id=sub.id,
        status=sub.status,
        current_period_end=current_period_end,
        cancel_at_period_end=cancel_at,
    )


def is_dev_grant(sub: Subscription) -> bool:
    return sub.stripe_subscription_id.startswith(DEV_GRANT_PREFIX)


def extract_wallet_from_customer(customer_id: str) -> str | None:
    configure_stripe()
    customer = stripe.Customer.retrieve(customer_id)
    if getattr(customer, "deleted", False):
        return None
    metadata = getattr(customer, "metadata", None) or {}
    return event_object_dict(metadata).get("wallet_address")


def pull_subscription_from_stripe(wallet: str) -> Subscription | None:
    customer_id = get_customer_id(wallet)
    if not customer_id:
        return get_subscription(wallet)
    configure_stripe()
    try:
        listed = stripe.Subscription.list(
            customer=customer_id,
            status="all",
            limit=10,
        )
        data = list(listed.data)
        sub = (
            next((s for s in data if s.status in PREMIUM_STATUSES), None)
            or next((s for s in data if s.status == "past_due"), None)
            or (data[0] if data else None)
        )
        if not sub:
            return get_subscription(wallet)
        apply_subscription_to_db(wallet, customer_id, sub)
        return get_subscription(wallet)
    except Exception:
        logger.exception("pull subscription failed for %s", wallet)
        return get_subscription(wallet)


def ensure_customer(wallet: str) -> str:
    configure_stripe()
    customer = stripe.Customer.create(metadata={"wallet_address": wallet})
    set_customer_mapping(wallet, customer.id)
    return customer.id


def create_checkout_session(
    *,
    wallet: str,
    success_url: str,
    cancel_url: str,
) -> stripe.checkout.Session:
    configure_stripe()
    price_id = settings.STRIPE_PRICE_ID
    if not price_id.startswith("price_"):
        msg = (
            "STRIPE_PRICE_ID must be a Price id (price_…), not a Product id (prod_…). "
            "In Stripe: Product → open the product → Pricing → copy the Price id."
        )
        raise ValueError(msg)

    params: dict[str, Any] = {
        "mode": "subscription",
        "line_items": [{"price": price_id, "quantity": 1}],
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": wallet,
        "allow_promotion_codes": True,
        "payment_method_collection": "if_required",
        "subscription_data": {"metadata": {"wallet_address": wallet}},
        "metadata": {"wallet_address": wallet},
    }
    return _create_checkout(wallet, params)


def create_handle_checkout_session(
    *,
    wallet: str,
    handle: str,
    seed_uid: str,
    success_url: str,
    cancel_url: str,
) -> stripe.checkout.Session:
    """
    Checkout for one handle at its one-time price (permapress 0303). Nothing holds the
    handle while the author pays; the webhook claims it, or refunds when someone else
    claimed it first. The metadata rides on the PaymentIntent too, so a refund or a
    dispute in the Dashboard names the handle.
    """
    configure_stripe()
    price_id = settings.STRIPE_HANDLE_PRICE_ID
    if not price_id.startswith("price_"):
        msg = "Handles can't be bought here: STRIPE_HANDLE_PRICE_ID isn't set."
        raise ValueError(msg)
    metadata = {
        "wallet_address": wallet,
        "purchase": purchase.PURCHASE_HANDLE,
        "handle": handle,
        "seed_uid": seed_uid,
    }
    params: dict[str, Any] = {
        "mode": "payment",
        "line_items": [{"price": price_id, "quantity": 1}],
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": wallet,
        "metadata": metadata,
        "payment_intent_data": {"metadata": metadata},
        # Cards (and the wallets that pay by card) settle before Checkout returns. A
        # delayed method would complete the session unpaid and never claim.
        "payment_method_types": ["card"],
    }
    return _create_checkout(wallet, params)


def _create_checkout(wallet: str, params: dict[str, Any]) -> stripe.checkout.Session:
    """Create a Checkout session for the wallet's customer, replacing a stale one."""
    customer_id = get_customer_id(wallet) or ensure_customer(wallet)
    try:
        return stripe.checkout.Session.create(customer=customer_id, **params)
    except stripe.StripeError as first_err:
        if STALE_CUSTOMER_RE.search(str(first_err)):
            clear_customer_mapping(wallet)
            customer_id = ensure_customer(wallet)
            return stripe.checkout.Session.create(customer=customer_id, **params)
        raise


def create_portal_session(
    *,
    wallet: str,
    return_url: str,
) -> stripe.billing_portal.Session:
    configure_stripe()
    customer_id = get_customer_id(wallet)
    if not customer_id:
        msg = "No billing customer for this wallet"
        raise ValueError(msg)
    return stripe.billing_portal.Session.create(
        customer=customer_id,
        return_url=return_url,
    )


def handle_stripe_event(event: stripe.Event) -> None:  # noqa: C901, PLR0911, PLR0912
    configure_stripe()
    event_type = event["type"]
    obj = event_object_dict(event["data"]["object"])

    if event_type == "checkout.session.completed":
        if obj.get("mode") == "payment":
            # A one-time payment for a handle: claim it, or refund in full (0303).
            bought = purchase.bought_handle(obj)
            if bought:
                if bought.customer_id:
                    set_customer_mapping(bought.wallet, bought.customer_id)
                purchase.claim_or_refund(bought)
            return
        if obj.get("mode") != "subscription":
            return
        raw_sub = obj.get("subscription")
        sub_id = raw_sub if isinstance(raw_sub, str) else (raw_sub or {}).get("id")
        raw_customer = obj.get("customer")
        customer_id = (
            raw_customer
            if isinstance(raw_customer, str)
            else (raw_customer or {}).get("id")
        )
        if not sub_id or not customer_id:
            return
        metadata = obj.get("metadata") or {}
        if not isinstance(metadata, dict):
            metadata = event_object_dict(metadata)
        wallet_raw = (
            obj.get("client_reference_id")
            or metadata.get("wallet_address")
            or extract_wallet_from_customer(customer_id)
        )
        if not wallet_raw:
            return
        wallet = normalize_wallet_safe(wallet_raw)
        if not wallet:
            return
        sub = stripe.Subscription.retrieve(sub_id)
        set_customer_mapping(wallet, customer_id)
        apply_subscription_to_db(wallet, customer_id, sub)
        notify_subscription_started.delay(
            wallet=wallet,
            stripe_customer_id=customer_id,
            stripe_subscription_id=sub.id,
            status=sub.status,
        )
        return

    if event_type == "charge.refunded":
        # A full refund takes the handle back (0303); a partial one changes nothing.
        if obj.get("refunded") is True:
            purchase.retire_bought(obj.get("payment_intent"))
        return

    if event_type == "charge.dispute.closed":
        if obj.get("status") == "lost":
            purchase.retire_bought(obj.get("payment_intent"))
        return

    if event_type in {
        "customer.subscription.updated",
        "customer.subscription.deleted",
    }:
        raw_customer = obj.get("customer")
        customer_id = (
            raw_customer
            if isinstance(raw_customer, str)
            else (raw_customer or {}).get("id")
        )
        if not customer_id:
            return
        wallet_raw = extract_wallet_from_customer(customer_id)
        if not wallet_raw:
            return
        wallet = normalize_wallet_safe(wallet_raw)
        if not wallet:
            return
        set_customer_mapping(wallet, customer_id)
        # Stripe doesn't promise event order, so sync what the subscription is now,
        # not the event's snapshot of it.
        sub_id = obj.get("id")
        sub = (
            stripe.Subscription.retrieve(sub_id)
            if isinstance(sub_id, str)
            else stripe.Subscription.construct_from(obj, stripe.api_key)
        )
        apply_subscription_to_db(wallet, customer_id, sub)
        if sub.status in ENDED_STATUSES:
            # Premium ended: turn its Auto-publish off and say which (0222).
            from permapress_api.auto_publish.services import (  # noqa: PLC0415
                turn_off_for_ended_subscription,
            )

            turn_off_for_ended_subscription(wallet)


def friendly_checkout_error(exc: BaseException, setting: str, price_id: str) -> str:
    """
    A Checkout failure in words an operator can act on. ``setting`` names the price
    setting the session used and ``price_id`` is its value, so a handle checkout
    points at ``STRIPE_HANDLE_PRICE_ID`` and a subscription at ``STRIPE_PRICE_ID``.
    """
    msg = str(exc)
    if re.search(
        r"No such price|Invalid.*price",
        msg,
        re.IGNORECASE,
    ) or price_id.startswith(
        "prod_",
    ):
        return (
            f"{setting} must be a Price id starting with price_ "
            "(not a Product id prod_…). Product → Pricing → copy Price id."
        )
    if re.search(r"Invalid API Key|authentication|permission", msg, re.IGNORECASE):
        return (
            "Stripe rejected the request. Use a restricted STRIPE_API_KEY "
            "(rk_test_… locally) with Checkout/Customers/Subscriptions write, "
            f"a real {setting}, then restart. See billing README."
        )
    return msg
