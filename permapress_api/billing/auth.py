"""Who may call an ``/api/`` view: the bases that check it before the handler runs.

Every ``/api/`` view derives from ``WalletAPIView`` (the owner's billing JWT),
``OwnerOrSupportAPIView`` in ``auto_publish/auth.py`` (that, or a support token) or
``PublicAPIView``; ``tests/test_api_view_bases.py`` fails on one that doesn't.

The 401 bodies ("Unauthorized", "Invalid token") are part of the SPA contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import jwt
from rest_framework import status
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from permapress_api.billing.jwt_utils import verify_billing_jwt

if TYPE_CHECKING:
    from django.http import HttpRequest
    from rest_framework.request import Request


def json_object(request: Request) -> dict:
    """The request's JSON body when it is an object, else an empty dict.

    A body of ``[]`` or ``null`` reaches a view as a list or None, so reading it with
    ``.get`` would answer 500 where the view means its own 400 for a missing field.
    """
    data = request.data
    return data if isinstance(data, dict) else {}


def bearer_token(request: Request | HttpRequest) -> str | None:
    auth = request.headers.get("authorization", "")
    if not auth.startswith("Bearer "):
        return None
    token = auth[7:].strip()
    return token or None


def wallet_from_token(token: str) -> str | None:
    """The wallet a billing JWT names, or None if it doesn't verify."""
    try:
        return verify_billing_jwt(token)
    except jwt.PyJWTError:
        return None


def wallet_from_request(request: Request) -> tuple[str | None, Response | None]:
    token = bearer_token(request)
    if not token:
        return None, Response(
            {"error": "Unauthorized"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    wallet = wallet_from_token(token)
    if wallet is None:
        return None, Response(
            {"error": "Invalid token"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    return wallet, None


class RefusedError(Exception):
    """Raised by ``sign_in`` with the response to send in place of the handler's."""

    def __init__(self, response: Response) -> None:
        super().__init__()
        self.response = response


class PublicAPIView(APIView):
    """An endpoint anyone may call, with no token."""

    permission_classes = [AllowAny]
    authentication_classes = []


class SignedInAPIView(APIView):
    """
    Runs ``sign_in`` before the handler, so no handler runs for a caller it refuses.
    A view for a wallet derives from ``WalletAPIView`` or ``OwnerOrSupportAPIView``;
    only one that takes some other token derives from this and writes its own.
    """

    # DRF's own checks stay out of the way: they would answer 403 with other bodies.
    permission_classes = [AllowAny]
    authentication_classes = []

    def initial(self, request: Request, *args, **kwargs) -> None:
        # Throttles run in here, first, so they count refused requests too.
        super().initial(request, *args, **kwargs)
        # OPTIONS, and the 405 for a method with no handler, are the same for everyone.
        method = (request.method or "").lower()
        if (
            method != "options"
            and method in self.http_method_names
            and hasattr(self, method)
        ):
            self.sign_in(request)

    def sign_in(self, request: Request) -> None:
        """Keep who is calling on ``self``, or raise ``RefusedError``."""
        raise NotImplementedError

    def handle_exception(self, exc: Exception) -> Response:
        if isinstance(exc, RefusedError):
            return exc.response
        return super().handle_exception(exc)


class WalletAPIView(SignedInAPIView):
    """The owner alone, by billing JWT; the handler reads ``self.wallet``."""

    wallet: str

    def sign_in(self, request: Request) -> None:
        wallet, err = wallet_from_request(request)
        if err:
            raise RefusedError(err)
        assert wallet is not None
        self.wallet = wallet
