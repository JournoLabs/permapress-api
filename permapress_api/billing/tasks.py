"""Celery tasks for billing (ops alerts, future email jobs)."""

from __future__ import annotations

from celery import shared_task
from django.core.mail import mail_admins


@shared_task()
def notify_subscription_started(
    *,
    wallet: str,
    stripe_customer_id: str,
    stripe_subscription_id: str,
    status: str,
) -> None:
    """Ops alert when Checkout completes a new subscription."""
    subject = f"New PermaPress subscription ({status})"
    message = (
        f"Wallet: {wallet}\n"
        f"Stripe customer: {stripe_customer_id}\n"
        f"Stripe subscription: {stripe_subscription_id}\n"
        f"Status: {status}\n"
    )
    mail_admins(subject=subject, message=message, fail_silently=False)
