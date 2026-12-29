"""
What a wallet may upload, and what it has (permapress 0354).

It is kept in Postgres and not the cache, because the cache ignores Redis errors and
would stop limiting while Redis is down.
"""

from __future__ import annotations

import hashlib
import logging
import secrets
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.db import transaction
from django.db.models import Min
from django.db.models import Sum

from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.uploads.models import AllowanceOverride
from permapress_api.uploads.models import PublishPass
from permapress_api.uploads.models import UploadCharge

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

WINDOW = timedelta(days=30)
SHARED_WINDOW = timedelta(hours=24)
# The advisory lock every charge takes. Any constant no other code locks on.
LOCK_KEY = 7_481_354
ALERT_PERCENTS = (100, 80)


@dataclass(frozen=True)
class Allowance:
    used_bytes: int
    limit_bytes: int
    # When the oldest upload that counts stops counting; None when none does.
    frees_at: datetime | None

    @property
    def left_bytes(self) -> int:
        return max(0, self.limit_bytes - self.used_bytes)


@dataclass(frozen=True)
class Reservation:
    charge_id: UUID | None = None
    # "pass", "allowance" or "shared"; None when it was charged.
    refusal: str | None = None


def charge_for(size: int) -> int:
    """What an upload of ``size`` bytes counts for."""
    return max(size, settings.UPLOAD_MIN_CHARGE_BYTES)


def allowance_for(wallet: str, now: datetime) -> Allowance:
    wallet = wallet.lower()
    counted = _counted().filter(wallet=wallet, created_at__gt=now - WINDOW)
    totals = counted.aggregate(used=Sum("charged_bytes"), oldest=Min("created_at"))
    oldest = totals["oldest"]
    return Allowance(
        used_bytes=totals["used"] or 0,
        limit_bytes=_limit(wallet),
        frees_at=oldest + WINDOW if oldest else None,
    )


def refusal_for(wallet: str, size: int, now: datetime) -> str | None:
    """Why an upload of ``size`` bytes would be refused, or None."""
    charged = charge_for(size)
    if charged > allowance_for(wallet, now).left_bytes:
        return "allowance"
    if (
        not wallet_is_premium(wallet)
        and _shared_used(now) + charged > settings.UPLOAD_SHARED_DAILY_BYTES
    ):
        return "shared"
    return None


def issue_pass(wallet: str, now: datetime) -> str:
    """A new pass's token. Only its hash is stored."""
    wallet = wallet.lower()
    PublishPass.objects.filter(wallet=wallet, expires_at__lte=now).delete()
    token = secrets.token_urlsafe(32)
    PublishPass.objects.create(
        token_hash=_hash(token),
        wallet=wallet,
        created_at=now,
        expires_at=now + timedelta(days=settings.UPLOAD_PASS_DAYS),
    )
    return token


def reserve(token: str, size: int, now: datetime) -> Reservation:
    """Charge an upload to its pass's wallet, before any of it is sent."""
    held = PublishPass.objects.filter(
        token_hash=_hash(token),
        expires_at__gt=now,
    ).first()
    if held is None:
        return Reservation(refusal="pass")
    with transaction.atomic():
        _lock()
        refusal = refusal_for(held.wallet, size, now)
        shared = not wallet_is_premium(held.wallet)
        charge_id = None
        if refusal is None:
            charge_id = UploadCharge.objects.create(
                publish_pass=held,
                wallet=held.wallet,
                bytes=size,
                charged_bytes=charge_for(size),
                shared=shared,
                created_at=now,
            ).pk
        shared_used = _shared_used(now) if shared else 0
    if shared:
        _warn(shared_used, now, full=refusal == "shared")
    return Reservation(charge_id, refusal)


def settle(charge_id: UUID, *, stored: bool) -> None:
    """Record how a charged upload ended. The first answer stands."""
    state = UploadCharge.State.STORED if stored else UploadCharge.State.REFUSED
    UploadCharge.objects.filter(
        pk=charge_id,
        state=UploadCharge.State.RESERVED,
    ).update(state=state)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _counted() -> QuerySet[UploadCharge]:
    return UploadCharge.objects.exclude(state=UploadCharge.State.REFUSED)


def _limit(wallet: str) -> int:
    override = AllowanceOverride.objects.filter(pk=wallet).first()
    if override is not None:
        return override.limit_bytes
    if wallet_is_premium(wallet):
        return settings.UPLOAD_ALLOWANCE_PREMIUM_BYTES
    return settings.UPLOAD_ALLOWANCE_BYTES


def _shared_used(now: datetime) -> int:
    counted = _counted().filter(shared=True, created_at__gt=now - SHARED_WINDOW)
    return counted.aggregate(used=Sum("charged_bytes"))["used"] or 0


def _lock() -> None:
    """
    Wait for any other charge to commit. One lock for every wallet, because the
    shared limit is one number. Held until this transaction ends.
    """
    # SQLite, which most tests run on, has no advisory locks.
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_advisory_xact_lock(%s)", [LOCK_KEY])


def _warn(used: int, now: datetime, *, full: bool) -> None:
    """Log the shared limit filling up, once a day for each mark; Sentry reads it."""
    limit = settings.UPLOAD_SHARED_DAILY_BYTES
    for percent in ALERT_PERCENTS:
        if (full and percent == ALERT_PERCENTS[0]) or used * 100 >= limit * percent:
            if cache.add(f"uploads:shared:{percent}:{now:%Y-%m-%d}", 1, 60 * 60 * 24):
                logger.error(
                    "Uploads without Premium are at %s%% of the shared daily limit",
                    percent,
                )
            return
