"""Billing + Thirdweb SIWE auth endpoints (path/JSON parity with Bun billing-api)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

import stripe
from django.conf import settings
from django.http import HttpRequest
from django.http import JsonResponse
from django.utils.decorators import method_decorator
from django.views import View
from django.views.decorators.csrf import csrf_exempt
from rest_framework import status
from rest_framework.response import Response

from permapress_api.billing import services
from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.auth import json_object
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.siwe import generate_login_payload
from permapress_api.billing.siwe import normalize_wallet
from permapress_api.billing.siwe import verify_login_payload
from permapress_api.billing.stripe_objects import price_configured
from permapress_api.features import environment
from permapress_api.features import feature_served
from permapress_api.features import tester_features
from permapress_api.handles import purchase
from permapress_api.throttles import AddressThrottle
from permapress_api.throttles import LimitedAPIView

if TYPE_CHECKING:
    from collections.abc import Callable

    from rest_framework.request import Request

logger = logging.getLogger(__name__)


def capabilities() -> list[str]:
    """What this deployment can serve, for the web's deploy gate (0171).

    A name is added when an endpoint the web may depend on ships, and removed only
    when that endpoint is (expand, then contract). A change the web can't use without
    a deploy here gets a new name (``auto-publish.v2``) rather than reusing one. A
    name is listed only when this deployment can perform it: billing needs Stripe. A
    dark feature's name is listed only where ``feature_served`` says so (permapress
    0291): on for everyone here, or for testers only (0305).
    """
    names = ["auth", "beta", "auto-publish", "auto-publish.test-outcome"]
    if price_configured(settings.STRIPE_PRICE_ID):
        names.append("billing")
    if feature_served("feed-link-back"):
        names.append("feed-link-back")
    if feature_served("handles"):
        names.append("handles")
        # Buying a handle needs its one-time price (0303).
        if purchase.purchase_available():
            names.append("handles.buy")
    if feature_served("owner-removes-key"):
        names.append("keys-to-remove")
    if feature_served("feed-item-updates"):
        names.append("feed-item-updates")
    if feature_served("archive-migration"):
        names.append("archive-migration")
    if feature_served("publish-allowance"):
        names.append("publish-allowance")
    if feature_served("stand-ins"):
        names.append("stand-ins")
    return sorted(names)


class HealthView(PublicAPIView):
    def get(self, request: Request) -> Response:
        return Response(
            {
                "ok": True,
                "sha": settings.DEPLOY_SHA or None,
                "version": settings.DEPLOY_VERSION or None,
                "seedSdk": settings.SEED_SDK_VERSION or None,
                "chainId": settings.CHAIN_ID,
                "environment": environment(),
                "capabilities": capabilities(),
            },
        )


class SignInIPThrottle(AddressThrottle):
    scope = "sign_in_ip"
    rate_setting = "SIGN_IN_IP_THROTTLE_RATE"


class AuthPayloadView(LimitedAPIView, PublicAPIView):
    throttle_classes = [SignInIPThrottle]

    def get(self, request: Request) -> Response:
        address = request.query_params.get("address")
        chain_id_raw = request.query_params.get("chainId")
        if not address:
            return Response(
                {"error": "Missing address"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            normalized = normalize_wallet(address)
        except ValueError:
            return Response(
                {"error": "Invalid address"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        chain_id = None
        if chain_id_raw is not None:
            try:
                chain_id = int(chain_id_raw)
            except ValueError:
                chain_id = None
        payload = generate_login_payload(normalized, chain_id=chain_id)
        return Response({"payload": payload})


class AuthLoginView(LimitedAPIView, PublicAPIView):
    throttle_classes = [SignInIPThrottle]

    def post(self, request: Request) -> Response:
        data = json_object(request)
        payload = data.get("payload")
        signature = data.get("signature")
        if not payload or not signature:
            return Response(
                {"error": "Missing payload or signature"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(payload, dict):
            return Response(
                {"error": "Invalid JSON"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        valid, error = verify_login_payload(payload, str(signature))
        if not valid:
            return Response(
                {"error": error or "Verification failed"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        try:
            wallet = normalize_wallet(str(payload["address"]))
        except ValueError, KeyError:
            return Response(
                {"error": "Invalid address"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        token = sign_billing_jwt(wallet)
        return Response({"token": token, "wallet": wallet})


class TesterFeaturesView(WalletAPIView):
    """The tester-only flags on here for the caller (permapress 0305).

    Flags on for everyone aren't listed: the web reads those from its own
    features.json. Nothing records who asked.
    """

    def get(self, request: Request) -> Response:
        wallet = self.wallet
        return Response(
            {"features": tester_features(wallet)},
            headers={"Cache-Control": "no-store"},
        )


class BillingStatusView(WalletAPIView):
    def get(self, request: Request) -> Response:
        wallet = self.wallet
        customer_id = services.get_customer_id(wallet)
        row = (
            services.pull_subscription_from_stripe(wallet)
            if customer_id
            else services.get_subscription(wallet)
        )
        if not row:
            return Response(
                {
                    "status": "none",
                    "currentPeriodEnd": None,
                    "cancelAtPeriodEnd": False,
                },
            )
        return Response(
            {
                "status": row.status,
                "currentPeriodEnd": row.current_period_end,
                "cancelAtPeriodEnd": row.cancel_at_period_end,
            },
        )


class BillingCheckoutView(WalletAPIView):
    def post(self, request: Request) -> Response:
        wallet = self.wallet
        data = json_object(request)
        buying_handle = data.get("purchase") == purchase.PURCHASE_HANDLE
        if buying_handle:
            # A non-tester where handles are tester-only: 404 before all else (0305).
            off = purchase.handles_off_for(wallet)
            if off:
                return off
        success_url = data.get("successUrl")
        cancel_url = data.get("cancelUrl")
        if not success_url or not cancel_url:
            return Response(
                {"error": "Missing successUrl or cancelUrl"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if buying_handle:
            return _handle_checkout(wallet, request, str(success_url), str(cancel_url))
        return _session_response(
            lambda: services.create_checkout_session(
                wallet=wallet,
                success_url=str(success_url),
                cancel_url=str(cancel_url),
            ),
            "STRIPE_PRICE_ID",
        )


def _session_response(
    create: Callable[[], stripe.checkout.Session],
    price_setting: str,
) -> Response:
    """
    Run ``create`` (a Checkout Session factory) and answer with its URL. A ValueError
    is the caller's mistake (400); any other failure is a 500 whose text names
    ``price_setting``, the setting holding the price the session used.
    """
    try:
        session = create()
    except ValueError as exc:
        return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
    except Exception as exc:
        logger.exception("checkout failed (%s)", price_setting)
        return Response(
            {
                "error": services.friendly_checkout_error(exc, price_setting),
            },
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    if not session.url:
        return Response(
            {"error": "Stripe did not return a session URL"},
            status=status.HTTP_500_INTERNAL_SERVER_ERROR,
        )
    return Response({"url": session.url})


def _handle_checkout(
    wallet: str,
    request: Request,
    success_url: str,
    cancel_url: str,
) -> Response:
    """
    Checkout for one handle at its one-time price (permapress 0303). The caller has
    already checked that handles are on for ``wallet`` (0305).
    """
    if not purchase.purchase_available():
        return Response(
            {"error": "Handles can't be bought here."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    data = json_object(request)
    seed_uid = data.get("seedUid")
    handle, err = purchase.check_purchase(wallet, data.get("handle"), seed_uid)
    if err:
        return err
    assert handle is not None
    return _session_response(
        lambda: services.create_handle_checkout_session(
            wallet=wallet,
            handle=handle,
            seed_uid=str(seed_uid),
            success_url=success_url,
            cancel_url=cancel_url,
        ),
        "STRIPE_HANDLE_PRICE_ID",
    )


class BillingPortalView(WalletAPIView):
    def post(self, request: Request) -> Response:
        wallet = self.wallet
        return_url = json_object(request).get("returnUrl")
        if not return_url:
            return Response(
                {"error": "Missing returnUrl"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            portal = services.create_portal_session(
                wallet=wallet,
                return_url=str(return_url),
            )
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        except stripe.StripeError as exc:
            logger.exception("portal failed for %s", wallet)
            if services.STALE_CUSTOMER_RE.search(str(exc)):
                # The mapping stays: a key in the wrong mode reads the same, and the
                # portal has no new customer to replace it with, as Checkout does.
                return Response(
                    {"error": services.NO_BILLING_CUSTOMER},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            return Response(
                {
                    "error": (
                        "Couldn't open the billing portal. Try again in a few minutes."
                    ),
                },
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        return Response({"url": portal.url})


@method_decorator(csrf_exempt, name="dispatch")
class StripeWebhookView(View):
    """Raw-body Stripe webhook (not DRF — signature needs unmodified body)."""

    def post(self, request: HttpRequest) -> JsonResponse:
        sig = request.headers.get("stripe-signature")
        if not sig:
            return JsonResponse({"error": "Missing stripe-signature"}, status=400)
        raw_body = request.body
        try:
            # Checks the signature with the webhook secret; it needs no API key.
            event = stripe.Webhook.construct_event(
                raw_body,
                sig,
                services.resolve_stripe_webhook_secret(),
            )
        except (ValueError, stripe.SignatureVerificationError) as exc:
            return JsonResponse({"error": f"Webhook signature: {exc}"}, status=400)

        if services.was_event_processed(event["id"]):
            return JsonResponse({"received": True, "duplicate": True})

        try:
            services.handle_stripe_event(event)
            services.mark_event_processed(event["id"])
        except Exception:
            logger.exception("stripe webhook")
            return JsonResponse({"error": "Webhook handler failed"}, status=500)
        return JsonResponse({"received": True})

    def http_method_not_allowed(self, request: HttpRequest, *args, **kwargs):
        return JsonResponse({"error": "Method not allowed"}, status=405)
