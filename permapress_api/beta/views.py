"""Private beta invite redeem + status (SPA contract)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Never
from uuid import UUID

import jwt
from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import Throttled
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle

from permapress_api.beta.jwt_utils import sign_beta_jwt
from permapress_api.beta.jwt_utils import verify_beta_jwt
from permapress_api.beta.models import BetaInvite
from permapress_api.beta.services import InviteRedeemError
from permapress_api.beta.services import redeem_invite
from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import SignedInAPIView
from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import json_object
from permapress_api.client_ip import address_key
from permapress_api.client_ip import client_ip

if TYPE_CHECKING:
    from rest_framework.request import Request
    from rest_framework.views import APIView


class BetaRedeemThrottle(SimpleRateThrottle):
    """Per-IP redeem throttle; rate from settings so tests can override it."""

    scope = "beta_redeem"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        return self.cache_format % {
            "scope": self.scope,
            "ident": address_key(client_ip(request)),
        }

    def get_rate(self) -> str:
        return settings.BETA_REDEEM_THROTTLE_RATE


class BetaRedeemView(PublicAPIView):
    throttle_classes = [BetaRedeemThrottle]

    def post(self, request: Request) -> Response:
        code = json_object(request).get("code")
        if not isinstance(code, str) or not code.strip():
            return Response(
                {"error": "Missing invite code"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            invite = redeem_invite(code)
        except InviteRedeemError:
            return Response(
                {"error": "Invalid invite code"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return Response(
            {
                "token": sign_beta_jwt(invite.id),
                "expiresAt": None,
            },
        )

    def throttled(self, request: Request, wait: float | None) -> Never:
        raise Throttled(
            wait=wait,
            detail="Too many attempts. Try again later.",
        )


class BetaStatusView(SignedInAPIView):
    # Signed in with the beta token an invite gives, not a wallet's. A docstring would
    # change the OPTIONS body, which prints it.

    def sign_in(self, request: Request) -> None:
        token = bearer_token(request)
        if not token:
            raise RefusedError(
                Response(
                    {"error": "Unauthorized"},
                    status=status.HTTP_401_UNAUTHORIZED,
                ),
            )
        if not _invite_is_live(token):
            raise RefusedError(
                Response(
                    {"error": "Invalid token"},
                    status=status.HTTP_401_UNAUTHORIZED,
                ),
            )

    def get(self, request: Request) -> Response:
        return Response({"unlocked": True})


def _invite_is_live(token: str) -> bool:
    try:
        invite = BetaInvite.objects.get(pk=UUID(verify_beta_jwt(token)))
    except jwt.PyJWTError, BetaInvite.DoesNotExist, ValueError:
        return False
    return invite.revoked_at is None
