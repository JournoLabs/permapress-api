"""
Support access (0219, 0224): who may act on an owner's Auto-publish, and what they did.

The owner acts with their billing JWT. PermaPress support acts with a short-lived
support token, minted from a staff session for one owner wallet, and only while that
owner's SupportAccess is on. Every support write is recorded as a FeedPipelineChange.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

import jwt
from django.conf import settings
from django.contrib.auth import get_user_model

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.models import SupportAccessChange

SUPPORT_TOKEN_TYP = "support"  # noqa: S105
SUPPORT_TOKEN_TTL = timedelta(hours=1)
STAFF_SUB_PREFIX = "staff:"
_DEV_SECRET = "dev-support-jwt-secret-change-me"  # noqa: S105

# The switches the owner holds, as the API names them and as the model does.
SWITCHES: tuple[tuple[str, str], ...] = (
    ("enabled", "enabled"),
    ("canCreate", "can_create"),
    ("canTurnOn", "can_turn_on"),
)

# What a support write may record, in this order (0219).
TRACKED_FIELDS: tuple[str, ...] = (
    "publication_seed_uid",
    "publication_name",
    "feed_url",
    "mapping_document",
    "publish_when",
    "unassigned_author",
    "unassigned_author_ref",
    "unassigned_author_name",
    "on_item_change",
    "enabled",
)


class SupportTokenError(Exception):
    """The support token is missing, invalid, expired, or support tokens are off."""


@dataclass(frozen=True, slots=True)
class Actor:
    """Who a request acts as: the owner's wallet, plus a staff user for support."""

    wallet: str
    staff_user_id: int | None = None

    @property
    def is_support(self) -> bool:
        return self.staff_user_id is not None


def _secret() -> str:
    """
    The signing secret, or "" when support tokens are off: unset, or the dev default
    outside DEBUG, so a production deploy never acts for owners on a known key.
    """
    secret = settings.SUPPORT_JWT_SECRET or ""
    if secret == _DEV_SECRET and not settings.DEBUG:
        return ""
    return secret


def support_tokens_available() -> bool:
    return bool(_secret())


def sign_support_token(*, staff_user_id: int, wallet: str) -> str:
    secret = _secret()
    if not secret:
        msg = "Support tokens are off: SUPPORT_JWT_SECRET is not set."
        raise SupportTokenError(msg)
    now = datetime.now(tz=UTC)
    return jwt.encode(
        {
            "typ": SUPPORT_TOKEN_TYP,
            "sub": f"{STAFF_SUB_PREFIX}{staff_user_id}",
            "act_for": wallet.lower(),
            "iat": now,
            "exp": now + SUPPORT_TOKEN_TTL,
        },
        secret,
        algorithm="HS256",
    )


def verify_support_token(token: str) -> Actor:
    secret = _secret()
    if not secret:
        msg = "Support tokens are off."
        raise SupportTokenError(msg)
    try:
        payload = jwt.decode(
            token,
            secret,
            algorithms=["HS256"],
            options={"require": ["sub", "exp", "act_for", "typ"]},
        )
    except jwt.PyJWTError as exc:
        raise SupportTokenError(str(exc)) from exc
    sub = payload.get("sub")
    act_for = payload.get("act_for")
    if (
        payload.get("typ") != SUPPORT_TOKEN_TYP
        or not isinstance(sub, str)
        or not sub.startswith(STAFF_SUB_PREFIX)
        or not sub[len(STAFF_SUB_PREFIX) :].isdigit()
        or not isinstance(act_for, str)
        or not act_for
    ):
        msg = "Invalid support token"
        raise SupportTokenError(msg)
    return Actor(
        wallet=act_for.lower(),
        staff_user_id=int(sub[len(STAFF_SUB_PREFIX) :]),
    )


def staff_user_is_active(user_id: int | None) -> bool:
    """The token's staff user still exists, is active and is still staff."""
    if user_id is None:
        return False
    user_model = get_user_model()
    return user_model.objects.filter(pk=user_id, is_active=True, is_staff=True).exists()


# ---- the owner's switches ------------------------------------------------------


def support_access_for(wallet: str) -> SupportAccess | None:
    return SupportAccess.objects.filter(pk=wallet.lower()).first()


def create_support_access_if_missing(wallet: str) -> SupportAccess:
    """
    Made once, at the wallet's first active subscription (0219). All three on only
    while SUPPORT_ACCESS_DEFAULT_ON is set (0224); an existing row is never changed,
    so renewing, lapsing or subscribing again leaves the owner's switches alone.
    """
    on = bool(settings.SUPPORT_ACCESS_DEFAULT_ON)
    access, _ = SupportAccess.objects.get_or_create(
        wallet_address=wallet.lower(),
        defaults={"enabled": on, "can_create": on, "can_turn_on": on},
    )
    return access


def support_access_to_dict(access: SupportAccess) -> dict[str, Any]:
    return {
        "enabled": access.enabled,
        "canCreate": access.can_create,
        "canTurnOn": access.can_turn_on,
        "updatedAt": access.updated_at.isoformat() if access.updated_at else None,
    }


class InvalidSupportAccessError(ValueError):
    """A switch value that isn't a boolean."""


def update_support_access(
    access: SupportAccess,
    data: dict[str, Any],
    *,
    staff_user_id: int | None = None,
    reason: str = "",
) -> SupportAccess:
    """
    Apply switches; absent keys keep their value. Logs each change, with the
    superuser and their reason when the change came from the admin (0241).
    """
    changed: list[tuple[str, bool]] = []
    for api_name, field in SWITCHES:
        if api_name not in data:
            continue
        value = data[api_name]
        if not isinstance(value, bool):
            msg = f"{api_name} must be true or false"
            raise InvalidSupportAccessError(msg)
        if getattr(access, field) != value:
            setattr(access, field, value)
            changed.append((field, value))
    if changed:
        access.save()
        SupportAccessChange.objects.bulk_create(
            SupportAccessChange(
                wallet_address=access.wallet_address,
                field=f,
                value=v,
                staff_user_id=staff_user_id,
                reason=reason,
            )
            for f, v in changed
        )
    return access


# ---- what support did ------------------------------------------------------------


def pipeline_snapshot(pipeline: FeedPipeline) -> dict[str, Any]:
    return {field: getattr(pipeline, field) for field in TRACKED_FIELDS}


def record_support_change(
    pipeline: FeedPipeline,
    actor: Actor,
    *,
    before: dict[str, Any] | None,
) -> FeedPipelineChange | None:
    """
    Record a support write (0219). `before` is the snapshot taken before the write,
    or None for a pipeline support just created. Owner writes are not recorded yet.
    Nothing is written when nothing changed.
    """
    if not actor.is_support:
        return None
    after = pipeline_snapshot(pipeline)
    if before is None:
        fields = ["created"]
        before_changed: dict[str, Any] = {}
        after_changed = after
    else:
        fields = [f for f in TRACKED_FIELDS if before.get(f) != after.get(f)]
        before_changed = {f: before.get(f) for f in fields}
        after_changed = {f: after.get(f) for f in fields}
    if not fields:
        return None
    return _record(pipeline, actor, fields, before_changed, after_changed)


def record_support_update_publish(
    pipeline: FeedPipeline,
    actor: Actor,
    update_ids: list[int],
) -> FeedPipelineChange | None:
    """Record a held change support published (0269). Changes no pipeline field."""
    if not actor.is_support or not update_ids:
        return None
    return _record(pipeline, actor, ["published_update"], {}, {"updates": update_ids})


def record_support_retry(
    pipeline: FeedPipeline,
    actor: Actor,
    runs: list[FeedItemRun],
) -> FeedPipelineChange | None:
    """Record items support tried again (0250). Changes no pipeline field."""
    if not actor.is_support or not runs:
        return None
    return _record(pipeline, actor, ["retried"], {}, {"runs": [r.pk for r in runs]})


def _record(
    pipeline: FeedPipeline,
    actor: Actor,
    fields: list[str],
    before: dict[str, Any],
    after: dict[str, Any],
) -> FeedPipelineChange:
    change = FeedPipelineChange.objects.create(
        pipeline=pipeline,
        actor=FeedPipelineChange.Actor.SUPPORT,
        staff_user_id=actor.staff_user_id,
        fields=fields,
        before=before,
        after=after,
    )
    # The owner hears about it by email, batched (0221).
    from permapress_api.auto_publish.notifications import schedule_support_changes_email  # noqa: PLC0415

    schedule_support_changes_email(change)
    return change
