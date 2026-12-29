"""
Upload passes for the app, and charging for the gateway proxy (permapress 0354).

``/api/publish/`` is the owner's. ``/internal/uploads/`` is seed-gateway-proxy's, which
charges each upload before it sends any of it on. Traefik routes the whole API host
here, so those check a shared secret and answer 404 without it.
"""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.cache import cache
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import json_object
from permapress_api.billing.auth import wallet_from_token
from permapress_api.features import feature_on
from permapress_api.features import feature_served
from permapress_api.uploads import allowance

if TYPE_CHECKING:
    from datetime import datetime
    from uuid import UUID

    from rest_framework.request import Request
    from rest_framework.views import APIView

    from permapress_api.uploads.allowance import Allowance

FLAG = "publish-allowance"
SHARED_FULL = (
    "Publishing without Premium is full for today. Try again tomorrow. "
    "Nothing was uploaded."
)
# Seed drops the body of a refused upload and keeps its status, so the app tells the
# reasons apart by status alone.
REFUSAL_STATUS = {
    "pass": status.HTTP_401_UNAUTHORIZED,
    "allowance": status.HTTP_402_PAYMENT_REQUIRED,
    "shared": status.HTTP_429_TOO_MANY_REQUESTS,
}
KIB = 1024


def format_size(size: int) -> str:
    """As the app's ``formatUploadBytes``."""
    if size < KIB:
        return f"{size} B"
    value, unit = size / KIB, "KB"
    if value >= KIB:
        value, unit = value / KIB, "MB"
    text = f"{value:.0f}" if value >= 10 else f"{value:.1f}".removesuffix(".0")  # noqa: PLR2004
    return f"{text} {unit}"


def allowance_json(held: Allowance) -> dict:
    return {
        "usedBytes": held.used_bytes,
        "limitBytes": held.limit_bytes,
        "freesAt": held.frees_at.isoformat() if held.frees_at else None,
    }


def over_allowance(size: int, held: Allowance) -> str:
    """Why a publish of ``size`` bytes doesn't fit, and what would change that."""
    needs = allowance.charge_for(size)
    left = format_size(held.left_bytes)
    text = f"This publish needs {format_size(needs)} and you have {left} left."
    if held.frees_at is None or needs > held.limit_bytes:
        text += f" One account can publish {format_size(held.limit_bytes)} in 30 days."
    else:
        text += f" More frees up on {held.frees_at.day} {held.frees_at:%B}."
    return f"{text} Nothing was uploaded."


def _size(value: object) -> int | None:
    """A byte count from JSON, or None when it isn't one."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


class PassThrottle(SimpleRateThrottle):
    scope = "publish_pass"
    rate = "60/hour"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        token = bearer_token(request)
        wallet = wallet_from_token(token) if token else None
        if wallet is None:
            return None  # the view refuses it
        return self.cache_format % {"scope": self.scope, "ident": wallet}


class PublishAPIView(WalletAPIView):
    """404 where the flag is off, before the token is read."""

    def sign_in(self, request: Request) -> None:
        if not feature_served(FLAG):
            raise Http404
        super().sign_in(request)
        if not feature_on(FLAG, self.wallet):
            raise Http404


class PublishPassView(PublishAPIView):
    throttle_classes = [PassThrottle]

    def post(self, request: Request) -> Response:
        # Absent when the app couldn't estimate it: there must be room for the least.
        size = _size(json_object(request).get("bytes", 0))
        if size is None:
            return Response(
                {"error": "bytes must be a whole number"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        now = timezone.now()
        held = allowance.allowance_for(self.wallet, now)
        refusal = allowance.refusal_for(self.wallet, size, now)
        if refusal:
            error = SHARED_FULL if refusal == "shared" else over_allowance(size, held)
            return Response(
                {"error": error, "code": refusal, "allowance": allowance_json(held)},
                status=status.HTTP_403_FORBIDDEN,
            )
        return Response(
            {
                "pass": allowance.issue_pass(self.wallet, now),
                "allowance": allowance_json(held),
            },
            status=status.HTTP_201_CREATED,
            headers={"Cache-Control": "no-store"},
        )


class PublishAllowanceView(PublishAPIView):
    def get(self, request: Request) -> Response:
        held = allowance.allowance_for(self.wallet, timezone.now())
        return Response(allowance_json(held), headers={"Cache-Control": "no-store"})


class MeterAPIView(PublicAPIView):
    """For seed-gateway-proxy alone, by the secret both hold."""

    def initial(self, request: Request, *args, **kwargs) -> None:
        secret = settings.UPLOAD_METER_SECRET
        sent = request.headers.get("X-Upload-Meter-Secret", "")
        if not secret or not hmac.compare_digest(sent.encode(), secret.encode()):
            raise Http404
        super().initial(request, *args, **kwargs)


class ReserveUploadView(MeterAPIView):
    def post(self, request: Request) -> Response:
        data = json_object(request)
        size = _size(data.get("bytes"))
        token = data.get("pass") or ""
        if size is None or not isinstance(token, str):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        now = timezone.now()
        if _over_hourly(str(data.get("ip") or "unknown"), now):
            return _refuse(status.HTTP_429_TOO_MANY_REQUESTS)
        if not feature_on(FLAG):
            return Response({"allow": True, "chargeId": None})
        made = allowance.reserve(token, size, now)
        if made.refusal:
            return _refuse(REFUSAL_STATUS[made.refusal])
        return Response({"allow": True, "chargeId": str(made.charge_id)})


class SettleUploadView(MeterAPIView):
    def post(self, request: Request, charge_id: UUID) -> Response:
        stored = json_object(request).get("stored")
        if not isinstance(stored, bool):
            return Response(status=status.HTTP_400_BAD_REQUEST)
        allowance.settle(charge_id, stored=stored)
        return Response(status=status.HTTP_204_NO_CONTENT)


def _refuse(code: int) -> Response:
    return Response({"allow": False, "status": code})


def _over_hourly(ip: str, now: datetime) -> bool:
    """Count an upload from ``ip``. The address is kept only as a cache key."""
    key = f"uploads:ip:{now:%Y%m%d%H}:{ip}"
    # `incr` on a missing key raises, and on Redis errors the cache answers None.
    if cache.add(key, 1, 60 * 60):
        return settings.UPLOAD_IP_HOURLY < 1
    try:
        count = cache.incr(key)
    except ValueError:
        return False
    return (count or 0) > settings.UPLOAD_IP_HOURLY
