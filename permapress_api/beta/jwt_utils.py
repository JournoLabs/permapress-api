"""HS256 beta unlock JWTs (typ=beta, jti=invite id)."""

from __future__ import annotations

from datetime import UTC
from datetime import datetime
from typing import TYPE_CHECKING
from typing import Any

import jwt
from django.conf import settings

if TYPE_CHECKING:
    from uuid import UUID


def sign_beta_jwt(invite_id: UUID | str) -> str:
    now = datetime.now(tz=UTC)
    return jwt.encode(
        {
            "typ": "beta",
            "jti": str(invite_id),
            "iat": now,
        },
        settings.BETA_JWT_SECRET,
        algorithm="HS256",
    )


def verify_beta_jwt(token: str) -> str:
    """Return invite id (jti) if token is a valid beta JWT."""
    payload: dict[str, Any] = jwt.decode(
        token,
        settings.BETA_JWT_SECRET,
        algorithms=["HS256"],
        options={"require": ["jti", "iat"]},
    )
    if payload.get("typ") != "beta":
        msg = "Invalid token type"
        raise jwt.InvalidTokenError(msg)
    jti = payload.get("jti")
    if not isinstance(jti, str) or not jti:
        msg = "Invalid token jti"
        raise jwt.InvalidTokenError(msg)
    return jti
