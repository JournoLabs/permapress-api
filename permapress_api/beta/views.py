"""Private beta invite redeem + status (SPA contract)."""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Never
from uuid import UUID

import jwt
from django.conf import settings
from rest_framework import status
from rest_framework.exceptions import Throttled
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.throttling import SimpleRateThrottle
from rest_framework.views import APIView

from permapress_api.beta.jwt_utils import sign_beta_jwt
from permapress_api.beta.jwt_utils import verify_beta_jwt
from permapress_api.beta.models import BetaInvite
from permapress_api.beta.services import InviteRedeemError
from permapress_api.beta.services import redeem_invite
from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import json_object

if TYPE_CHECKING:
    from rest_framework.request import Request


class BetaRedeemThrottle(SimpleRateThrottle):
    """Per-IP redeem throttle; rate from settings so tests can override it."""

    scope = "beta_redeem"

    def get_cache_key(self, request: Request, view: APIView) -> str | None:
        return self.cache_format % {
            "scope": self.scope,
            "ident": self.get_ident(request),
        }

    def get_rate(self) -> str:
        return settings.BETA_REDEEM_THROTTLE_RATE


class BetaRedeemView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []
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


class BetaStatusView(APIView):
    permission_classes = [AllowAny]
    authentication_classes = []

    def get(self, request: Request) -> Response:
        token = bearer_token(request)
        if not token:
            return Response(
                {"error": "Unauthorized"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        try:
            invite_id = verify_beta_jwt(token)
            invite = BetaInvite.objects.get(pk=UUID(invite_id))
        except jwt.PyJWTError, BetaInvite.DoesNotExist, ValueError:
            return Response(
                {"error": "Invalid token"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        if invite.revoked_at is not None:
            return Response(
                {"error": "Invalid token"},
                status=status.HTTP_401_UNAUTHORIZED,
            )
        return Response({"unlocked": True})
