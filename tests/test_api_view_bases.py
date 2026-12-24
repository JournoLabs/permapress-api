"""Every ``/api/`` view says who may call it, by its base (PA-0060).

A new view derives from ``WalletAPIView``, ``OwnerOrSupportAPIView`` or
``PublicAPIView``. The first two refuse a caller before the handler runs. That an
override of ``sign_in`` still does is ``test_sign_in_contract.py``'s to check.
"""

from __future__ import annotations

from django.urls import clear_url_caches
from django.urls import path
from drf_spectacular.views import SpectacularAPIView
from drf_spectacular.views import SpectacularSwaggerView
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from permapress_api.auto_publish.auth import OwnerOrSupportAPIView
from permapress_api.auto_publish.views import FeedResolveMediaView
from permapress_api.beta.views import BetaRedeemView
from permapress_api.beta.views import BetaStatusView
from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.views import AuthLoginView
from permapress_api.billing.views import AuthPayloadView
from permapress_api.billing.views import HealthView
from permapress_api.billing.views import StripeWebhookView
from permapress_api.handles.views import HandleResolveView
from permapress_api.ops_auth.views import AdminForwardAuthView
from tests.api_routes import ApiRoute
from tests.api_routes import api_routes

# Views that check something other than a wallet's or support's token. Each does so in
# its own code, so a new one needs a review of that code and a reason here.
OWN_CHECK: dict[type, str] = {
    BetaStatusView: "takes the beta token, in its own SignedInAPIView.sign_in",
    StripeWebhookView: "verifies Stripe's signature over the raw body; not a DRF view",
    AdminForwardAuthView: "Traefik's check of the Django staff session",
    SpectacularAPIView: "SERVE_PERMISSIONS: the Django staff session",
    SpectacularSwaggerView: "SERVE_PERMISSIONS: the Django staff session",
}

# Views anyone may call. Being here is a decision, not a way past the check.
PUBLIC: dict[type, str] = {
    HealthView: "the deploy gate and Settings read it",
    AuthPayloadView: "signing in starts here",
    AuthLoginView: "the SIWE signature is the check",
    BetaRedeemView: "the invite code is the check, throttled per IP",
    HandleResolveView: "the site opens /@{handle} for anyone",
    FeedResolveMediaView: "the opaque token in the path is the check",
}


def _unprotected(routes: list[ApiRoute]) -> list[str]:
    bases = (WalletAPIView, OwnerOrSupportAPIView, PublicAPIView)
    return [
        f"/{route.path} ({route.view})"
        for route in routes
        if route.view is None
        or not (issubclass(route.view, bases) or route.view in OWN_CHECK)
    ]


def test_every_api_view_derives_from_a_base() -> None:
    routes = api_routes()
    assert routes
    assert not _unprotected(routes)


def test_public_and_own_check_views_are_the_listed_ones() -> None:
    views = {route.view for route in api_routes() if route.view}
    assert {v for v in views if issubclass(v, PublicAPIView)} == PUBLIC.keys()
    assert OWN_CHECK.keys() <= views


class _ForgetfulView(APIView):
    """What each wallet view was: opted out of DRF's checks, with its own forgotten."""

    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request) -> Response:
        return Response({"secret": True})


def _function_view(request) -> Response:
    return Response({"secret": True})


def test_an_unprotected_view_is_found(monkeypatch) -> None:
    from config import urls  # noqa: PLC0415

    before = len(api_routes())
    monkeypatch.setattr(
        urls,
        "urlpatterns",
        [
            *urls.urlpatterns,
            path("api/forgetful", _ForgetfulView.as_view()),
            path("api/function", _function_view),
        ],
    )
    clear_url_caches()
    try:
        routes = api_routes()
        assert len(routes) == before + 2
        assert [line.split()[0] for line in _unprotected(routes)] == [
            "/api/forgetful",
            "/api/function",
        ]
    finally:
        monkeypatch.undo()
        clear_url_caches()
