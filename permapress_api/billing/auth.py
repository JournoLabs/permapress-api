"""Bearer token and wallet extraction shared by every view that takes a billing JWT.

The 401 bodies ("Unauthorized", "Invalid token") are part of the SPA contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import jwt
from rest_framework import status
from rest_framework.response import Response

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
