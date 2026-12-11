"""HS256 billing JWTs keyed to wallet address (parity with Bun billing-api)."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import jwt
from django.conf import settings

JWT_TTL = timedelta(days=7)


def sign_billing_jwt(wallet_address: str) -> str:
    now = datetime.now(tz=UTC)
    return jwt.encode(
        {
            "typ": "thirdweb_wallet",
            "sub": wallet_address.lower(),
            "iat": now,
            "exp": now + JWT_TTL,
        },
        settings.BILLING_JWT_SECRET,
        algorithm="HS256",
    )


def verify_billing_jwt(token: str) -> str:
    payload = jwt.decode(
        token,
        settings.BILLING_JWT_SECRET,
        algorithms=["HS256"],
        options={"require": ["sub", "exp"]},
    )
    # A support token is signed with its own secret and never reaches here, but if
    # one ever did it must not pass as the owner's billing session (0219).
    if payload.get("typ") == "support":
        msg = "Support tokens are not billing tokens"
        raise jwt.InvalidTokenError(msg)
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub:
        msg = "Invalid token subject"
        raise jwt.InvalidTokenError(msg)
    return sub.lower()
