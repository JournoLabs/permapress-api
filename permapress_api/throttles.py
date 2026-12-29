"""Limits on how often an endpoint may be called: by a wallet, an address and everyone.

A throttle names the ``scope`` it counts in and the setting its rate is in; views that
name the same throttle share its count. Counts are in the cache, so while Redis is down
nothing is limited.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Never

from django.conf import settings
from rest_framework.exceptions import Throttled
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import wallet_from_token
from permapress_api.client_ip import address_key
from permapress_api.client_ip import client_ip

if TYPE_CHECKING:
    from rest_framework.request import Request

TOO_MANY = "Too many requests. Try again later."


def _signed_in_wallet(request: Request) -> str | None:
    """Read from the token itself, because throttles run before the view signs in."""
    token = bearer_token(request)
    return wallet_from_token(token) if token else None


class _RateFromSettings(SimpleRateThrottle):
    rate_setting: str

    def get_rate(self) -> str:
        # Read on each request, so tests can override it.
        return getattr(settings, self.rate_setting)

    def _key(self, ident: str) -> str:
        return self.cache_format % {"scope": self.scope, "ident": ident}


class WalletThrottle(_RateFromSettings):
    """Per signed-in wallet. Other requests aren't counted; the view refuses them."""

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        wallet = _signed_in_wallet(request)
        return self._key(wallet) if wallet else None


class AddressThrottle(_RateFromSettings):
    """Per visitor's address, signed in or not."""

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        return self._key(address_key(client_ip(request)))


class EveryoneThrottle(_RateFromSettings):
    """All signed-in callers together. Requests the view will refuse don't use it up."""

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        return self._key("everyone") if _signed_in_wallet(request) else None


class LimitedAPIView(APIView):
    """Applies ``throttle_classes`` in order and answers 429 in the app's shape.

    It stops at the first that refuses. DRF would count the request in the rest too, so
    one caller past their own limit could use up the one everyone shares.
    """

    def check_throttles(self, request: Request) -> None:
        for throttle in self.get_throttles():
            if not throttle.allow_request(request, self):
                self.throttled(request, throttle.wait())

    def throttled(self, request: Request, wait: float | None) -> Never:
        refused = Throttled(wait)
        refused.detail = {"error": TOO_MANY}
        raise refused


class RemoteReadThrottle(EveryoneThrottle):
    """Reads of other sites while the author waits. Each can hold a thread for 20 s."""

    scope = "remote_read"
    rate_setting = "REMOTE_READ_THROTTLE_RATE"
