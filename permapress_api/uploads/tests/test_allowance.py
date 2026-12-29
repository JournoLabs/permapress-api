from __future__ import annotations

import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

import pytest
from django.core.cache import cache
from django.db import connection
from django.utils import timezone

from permapress_api.billing.models import Subscription
from permapress_api.uploads import allowance
from permapress_api.uploads.models import AllowanceOverride
from permapress_api.uploads.models import PublishPass
from permapress_api.uploads.models import UploadCharge

pytestmark = pytest.mark.django_db

MIB = 1024 * 1024
WALLET = "0x" + "a" * 40
State = UploadCharge.State


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()


def used(wallet: str = WALLET, now=None) -> int:
    return allowance.allowance_for(wallet, now or timezone.now()).used_bytes


def charge(size: int, wallet: str = WALLET, now=None, *, stored: bool | None = True):
    now = now or timezone.now()
    made = allowance.reserve(allowance.issue_pass(wallet, now), size, now)
    if made.charge_id and stored is not None:
        allowance.settle(made.charge_id, stored=stored)
    return made


def premium(wallet: str = WALLET) -> None:
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id="cus_x",
        status="active",
    )


def test_only_the_hash_of_a_pass_is_stored():
    token = allowance.issue_pass(WALLET, timezone.now())
    stored = PublishPass.objects.get()
    assert stored.token_hash == hashlib.sha256(token.encode()).hexdigest()
    assert stored.wallet == WALLET


def test_a_small_upload_counts_as_256_kib():
    charge(1000)
    assert used() == 256 * 1024
    assert UploadCharge.objects.get().bytes == 1000  # noqa: PLR2004


def test_the_upload_past_the_limit_is_refused():
    charge(24 * MIB)
    made = charge(2 * MIB)
    assert (made.charge_id, made.refusal) == (None, "allowance")
    assert used() == 24 * MIB


def test_an_upload_that_exactly_fits_is_charged():
    assert charge(25 * MIB).refusal is None


def test_a_charge_stops_counting_after_30_days():
    now = timezone.now()
    charge(24 * MIB, now=now)
    later = now + timedelta(days=30, seconds=1)
    assert allowance.allowance_for(WALLET, now).frees_at == now + timedelta(days=30)
    assert charge(2 * MIB, now=later).refusal is None
    assert used(now=later) == 2 * MIB


def test_a_refused_upload_gives_its_bytes_back():
    charge(5 * MIB, stored=False)
    assert used() == 0
    assert allowance.allowance_for(WALLET, timezone.now()).frees_at is None


def test_an_upload_nobody_settled_still_counts():
    charge(5 * MIB, stored=None)
    assert UploadCharge.objects.get().state == State.RESERVED
    assert used() == 5 * MIB


def test_a_settled_charge_is_not_settled_again():
    made = charge(5 * MIB)
    allowance.settle(made.charge_id, stored=False)
    assert UploadCharge.objects.get().state == State.STORED


def test_premium_has_its_own_limit_and_ignores_the_shared_one(settings):
    settings.UPLOAD_SHARED_DAILY_BYTES = 0
    premium()
    assert charge(100 * MIB).refusal is None
    assert UploadCharge.objects.get().shared is False
    assert allowance.allowance_for(WALLET, timezone.now()).limit_bytes == 1024 * MIB


def test_the_shared_limit_stops_a_wallet_with_room_left():
    now = timezone.now()
    for i in range(10):
        charge(25 * MIB, wallet=f"0x{i:040x}", now=now)
    assert charge(1, now=now).refusal == "shared"
    assert charge(1, now=now + timedelta(hours=24, seconds=1)).refusal is None


def test_the_shared_limit_warns_once_a_day(settings, caplog):
    settings.UPLOAD_SHARED_DAILY_BYTES = 10 * MIB
    charge(8 * MIB)
    charge(MIB)
    assert [r.levelname for r in caplog.records].count("ERROR") == 1
    charge(MIB, wallet="0x" + "b" * 40)
    charge(MIB, wallet="0x" + "b" * 40)
    assert [r.levelname for r in caplog.records].count("ERROR") == 2  # noqa: PLR2004


def test_an_expired_or_unknown_pass_is_refused():
    now = timezone.now()
    token = allowance.issue_pass(WALLET, now)
    late = allowance.reserve(token, 1, now + timedelta(days=30, seconds=1))
    assert late.refusal == "pass"
    assert allowance.reserve("made up", 1, now).refusal == "pass"
    assert allowance.reserve("", 1, now).refusal == "pass"


def test_an_override_replaces_the_limit():
    AllowanceOverride.objects.create(
        wallet=WALLET.upper().replace("0X", "0x"),
        limit_bytes=MIB,
        reason="a test",
    )
    assert allowance.allowance_for(WALLET, timezone.now()).limit_bytes == MIB
    assert charge(2 * MIB).refusal == "allowance"


@pytest.mark.skipif(
    connection.vendor != "postgresql",
    reason="SQLite has no advisory lock. To run it on Postgres: just test-postgres",
)
@pytest.mark.django_db(transaction=True)
def test_two_at_once_share_one_allowance():
    now = timezone.now()
    token = allowance.issue_pass(WALLET, now)
    workers = 8
    together = threading.Barrier(workers, timeout=60)

    def work(_index: int) -> str | None:
        try:
            connection.ensure_connection()
            together.wait()
            return allowance.reserve(token, 15 * MIB, now).refusal
        finally:
            connection.close()

    with ThreadPoolExecutor(workers) as pool:
        refusals = list(pool.map(work, range(workers)))

    assert refusals.count(None) == 1
    assert refusals.count("allowance") == workers - 1
