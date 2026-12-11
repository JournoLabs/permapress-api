"""Invite code hashing, one-time redeem, and invite email."""

from __future__ import annotations

import hashlib
import logging
import secrets
from typing import TYPE_CHECKING

from django.conf import settings
from django.core.mail import send_mail
from django.db import IntegrityError
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import timezone

from permapress_api.beta.models import BetaInvite

if TYPE_CHECKING:
    from datetime import datetime

logger = logging.getLogger(__name__)

# Crockford Base32 (no I/L/O/U); case-insensitive via normalize_code.
CROCKFORD_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
CODE_LENGTH = 8
_MAX_CODE_ATTEMPTS = 8


class InviteRedeemError(Exception):
    """Invite cannot be redeemed (unknown, expired, revoked, or already used)."""


class InviteEmailError(Exception):
    """Invite email could not be sent."""


class InviteRotateError(Exception):
    """Invite code cannot be rotated (e.g. already redeemed or revoked)."""


def normalize_code(code: str) -> str:
    return code.strip().lower()


def hash_code(code: str) -> str:
    normalized = normalize_code(code)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def generate_plaintext_code() -> str:
    return "".join(secrets.choice(CROCKFORD_ALPHABET) for _ in range(CODE_LENGTH))


def create_invite(
    *,
    label: str = "",
    email: str = "",
    expires_at: datetime | None = None,
) -> tuple[BetaInvite, str]:
    """Create an invite; returns (invite, plaintext_code)."""
    last_error: IntegrityError | None = None
    for _ in range(_MAX_CODE_ATTEMPTS):
        plaintext = generate_plaintext_code()
        stored = normalize_code(plaintext)
        try:
            invite = BetaInvite.objects.create(
                code_hash=hash_code(plaintext),
                code=stored,
                label=label,
                email=email,
                expires_at=expires_at,
            )
        except IntegrityError as exc:
            last_error = exc
            continue
        return invite, plaintext
    msg = "Could not allocate a unique invite code"
    raise RuntimeError(msg) from last_error


def rotate_invite_code(invite: BetaInvite) -> str:
    """Replace the invite code/hash. Returns plaintext. Does not email."""
    if invite.redeemed_at is not None:
        msg = "Cannot rotate a redeemed invite"
        raise InviteRotateError(msg)
    if invite.revoked_at is not None:
        msg = "Cannot rotate a revoked invite"
        raise InviteRotateError(msg)

    last_error: IntegrityError | None = None
    for _ in range(_MAX_CODE_ATTEMPTS):
        plaintext = generate_plaintext_code()
        invite.code_hash = hash_code(plaintext)
        invite.code = normalize_code(plaintext)
        invite.emailed_at = None
        try:
            invite.save(update_fields=["code_hash", "code", "emailed_at"])
        except IntegrityError as exc:
            last_error = exc
            continue
        return plaintext
    msg = "Could not allocate a unique invite code"
    raise RuntimeError(msg) from last_error


def invite_deep_link(plaintext: str) -> str:
    base = settings.AUTH_DOMAIN.rstrip("/")
    return f"{base}/?invite={normalize_code(plaintext)}"


def maybe_send_invite_email(invite: BetaInvite, plaintext: str) -> bool:
    """
    Send invite email if address is set and not yet emailed.

    Returns True if a message was sent. Raises InviteEmailError on SMTP failure
    after a send was attempted. No-ops (False) when email is blank, already
    emailed, redeemed, or revoked.
    """
    if not (invite.email or "").strip():
        return False
    if invite.emailed_at is not None:
        return False
    if invite.redeemed_at is not None or invite.revoked_at is not None:
        return False

    code = normalize_code(plaintext)
    deep_link = invite_deep_link(plaintext)
    context = {
        "code": code,
        "deep_link": deep_link,
        "label": invite.label,
        "email": invite.email,
    }
    subject = "Your PermaPress beta invite"
    text_body = render_to_string("emails/beta-invite.txt", context)
    html_body = render_to_string("emails/beta-invite.html", context)
    from_email = settings.DEFAULT_FROM_EMAIL or "webmaster@localhost"

    try:
        send_mail(
            subject=subject,
            message=text_body,
            from_email=from_email,
            recipient_list=[invite.email],
            html_message=html_body,
            fail_silently=False,
        )
    except Exception as exc:
        logger.exception("Failed to send beta invite email to %s", invite.email)
        msg = f"Failed to send invite email to {invite.email}"
        raise InviteEmailError(msg) from exc

    invite.emailed_at = timezone.now()
    invite.save(update_fields=["emailed_at"])
    return True


def redeem_invite(code: str) -> BetaInvite:
    """Mark invite redeemed and return it, or raise InviteRedeemError."""
    code_hash = hash_code(code)
    with transaction.atomic():
        try:
            invite = BetaInvite.objects.select_for_update().get(code_hash=code_hash)
        except BetaInvite.DoesNotExist as exc:
            raise InviteRedeemError from exc

        now = timezone.now()
        if invite.revoked_at is not None:
            raise InviteRedeemError
        if invite.expires_at is not None and invite.expires_at <= now:
            raise InviteRedeemError
        if invite.redeemed_at is not None:
            raise InviteRedeemError

        invite.redeemed_at = now
        invite.save(update_fields=["redeemed_at"])
        return invite
