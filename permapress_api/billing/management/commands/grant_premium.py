"""Make a wallet premium without Stripe, for local testing (twin, the feeds walk)."""

from __future__ import annotations

from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from permapress_api.auto_publish.support import create_support_access_if_missing
from permapress_api.billing import services
from permapress_api.billing.models import Subscription
from permapress_api.billing.siwe import normalize_wallet

# Never a real Stripe id, so no webhook or pull can match this row.
DEV_ID_PREFIX = services.DEV_GRANT_PREFIX
# 2100-01-01. Nothing reads it for entitlement; the Settings page shows it.
FAR_FUTURE = 4_102_444_800


class Command(BaseCommand):
    help = (
        "DEBUG only. Mark a wallet premium (an active Subscription with fake "
        "Stripe ids), or remove that grant with --revoke."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("wallet", help="0x address (any case)")
        parser.add_argument(
            "--revoke",
            action="store_true",
            help="Delete a grant made by this command",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.DEBUG:
            msg = "grant_premium only runs with DEBUG on. Use Stripe for real ones."
            raise CommandError(msg)
        try:
            wallet = normalize_wallet(options["wallet"])
        except ValueError as exc:
            msg = f"Not a wallet address: {options['wallet']!r}"
            raise CommandError(msg) from exc

        existing = services.get_subscription(wallet)
        is_dev_grant = bool(existing) and existing.stripe_customer_id.startswith(
            DEV_ID_PREFIX,
        )

        if options["revoke"]:
            if not existing:
                self.stdout.write(f"{wallet} has no subscription; nothing to revoke.")
                return
            if not is_dev_grant:
                msg = (
                    f"{wallet} has a Stripe subscription ({existing.status}); "
                    "not revoking it."
                )
                raise CommandError(msg)
            existing.delete()
            self.stdout.write(self.style.SUCCESS(f"Revoked premium for {wallet}"))
            return

        if existing and not is_dev_grant:
            msg = (
                f"{wallet} already has a Stripe subscription ({existing.status}). "
                "Use a fresh wallet, or cancel it in Stripe first."
            )
            raise CommandError(msg)

        # Status pulls from Stripe when a customer mapping exists, which would
        # overwrite this row. A local mapping only means a checkout was started.
        if services.get_customer_id(wallet):
            services.clear_customer_mapping(wallet)
            self.stdout.write(f"Cleared {wallet}'s Stripe customer mapping.")

        Subscription.objects.update_or_create(
            wallet_address=wallet,
            defaults={
                "stripe_customer_id": f"{DEV_ID_PREFIX}{wallet}",
                "stripe_subscription_id": f"{DEV_ID_PREFIX}{wallet}",
                "status": "active",
                "current_period_end": FAR_FUTURE,
                "cancel_at_period_end": False,
            },
        )
        # As the webhook does at a first active subscription (0219).
        create_support_access_if_missing(wallet)
        self.stdout.write(self.style.SUCCESS(f"{wallet} is premium."))
