from __future__ import annotations

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings

from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.billing.models import Customer
from permapress_api.billing.models import Subscription

WALLET = "0x00000000000000000000000000000000000000Aa"
LOWER = WALLET.lower()


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_grant_makes_the_wallet_premium() -> None:
    call_command("grant_premium", WALLET)
    assert wallet_is_premium(LOWER)
    call_command("grant_premium", WALLET)  # idempotent
    assert Subscription.objects.count() == 1


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_revoke_removes_only_a_dev_grant() -> None:
    call_command("grant_premium", WALLET)
    call_command("grant_premium", WALLET, "--revoke")
    assert not wallet_is_premium(LOWER)


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_a_stripe_subscription_is_left_alone() -> None:
    Subscription.objects.create(
        wallet_address=LOWER,
        stripe_customer_id="cus_real",
        stripe_subscription_id="sub_real",
        status="canceled",
        updated_at=1,
    )
    with pytest.raises(CommandError):
        call_command("grant_premium", WALLET)
    with pytest.raises(CommandError):
        call_command("grant_premium", WALLET, "--revoke")
    assert Subscription.objects.get(pk=LOWER).status == "canceled"


@pytest.mark.django_db
@override_settings(DEBUG=True)
def test_a_customer_mapping_is_cleared_so_status_does_not_pull() -> None:
    Customer.objects.create(wallet_address=LOWER, stripe_customer_id="cus_started")
    call_command("grant_premium", WALLET)
    assert not Customer.objects.filter(pk=LOWER).exists()


@pytest.mark.django_db
@override_settings(DEBUG=False)
def test_refuses_without_debug() -> None:
    with pytest.raises(CommandError):
        call_command("grant_premium", WALLET)
    assert not Subscription.objects.exists()
