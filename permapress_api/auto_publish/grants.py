"""Grant helpers for Seed publish automation session keys."""

from __future__ import annotations

import logging
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

from django.db import IntegrityError
from django.db import transaction
from django.utils import timezone
from eth_account import Account

from permapress_api.auto_publish import key_signer
from permapress_api.auto_publish.constants import OFF_KEY_EXPOSED
from permapress_api.auto_publish.crypto_utils import decrypt_private_key
from permapress_api.auto_publish.crypto_utils import encrypt_private_key
from permapress_api.auto_publish.key_removal import open_removal
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.models import current_chain_id

logger = logging.getLogger(__name__)

DEFAULT_GRANT_DAYS = 90
MIN_AUTHORIZATION_UID_LEN = 10

KEY_TURNED_OFF = (
    "This publish key was turned off and can't be used again. "
    "Turn on Auto-publish again to set up a new one."
)


class GrantRefusedError(Exception):
    """Confirm refused: the grant was revoked, or its key is one to remove (0301)."""


def _normalize_address(value: str) -> str:
    return value.strip().lower()


def _disable_kms_key(key_id: str) -> None:
    """
    Disable a replaced or revoked grant's KMS key, so nobody can sign with it, us
    included. A failure doesn't undo the grant change it follows: it is logged and
    tasks.disable_kms_key tries again with backoff.
    """
    if not key_id:
        return
    try:
        key_signer.disable_key(key_id)
    except Exception:
        logger.exception("key signer: couldn't disable KMS key %s; retrying", key_id)
        from permapress_api.auto_publish.tasks import disable_kms_key  # noqa: PLC0415

        transaction.on_commit(lambda: disable_kms_key.apply_async(args=[key_id]))


def grant_to_dict(grant: PublishAutomationGrant) -> dict[str, Any]:
    return {
        "walletAddress": grant.wallet_address,
        "managedAddress": grant.managed_address,
        "sessionKeyAddress": grant.session_key_address,
        "authorizationUid": grant.authorization_uid or None,
        "executorAddress": grant.executor_address or None,
        "expiresAt": grant.expires_at.isoformat() if grant.expires_at else None,
        "status": grant.status,
        "needsEnroll": grant.status != PublishAutomationGrant.Status.ACTIVE
        or (grant.expires_at is not None and grant.expires_at <= timezone.now()),
    }


def get_grant_for_wallet(wallet: str) -> PublishAutomationGrant | None:
    try:
        return PublishAutomationGrant.objects.on_this_chain().get(
            wallet_address=_normalize_address(wallet),
        )
    except PublishAutomationGrant.DoesNotExist:
        return None


def is_grant_active(grant: PublishAutomationGrant | None) -> bool:
    if grant is None:
        return False
    if grant.status != PublishAutomationGrant.Status.ACTIVE:
        return False
    if not grant.authorization_uid:
        return False
    return grant.expires_at is None or grant.expires_at > timezone.now()


def prepare_grant(
    *,
    wallet: str,
    managed_address: str,
    executor_address: str | None = None,
    expires_at: datetime | None = None,
) -> PublishAutomationGrant:
    """
    Create or rotate a pending grant keypair for enrollment.

    If an active non-expired grant already exists for the same managed address
    and executor, return it unchanged (client skips enroll). A grant enrolled for
    another executor (e.g. before the contract rollout) can't publish through the
    app's, so it is rotated. Without an executor (older clients) any active grant
    is kept.
    """
    wallet_n = _normalize_address(wallet)
    managed_n = _normalize_address(managed_address)
    executor_n = _normalize_address(executor_address) if executor_address else ""

    existing = get_grant_for_wallet(wallet_n)
    if (
        existing
        and is_grant_active(existing)
        and existing.managed_address == managed_n
        and (not executor_n or existing.executor_address == executor_n)
    ):
        return existing

    # The signer's key first: if it fails, no grant row has changed.
    if key_signer.enabled():
        key_id, session_addr = key_signer.create_key(
            f"{wallet_n}:{current_chain_id()}",
            managed_n,
        )
        encrypted = ""
    else:
        acct = Account.create()
        private_key = acct.key.hex()
        if not private_key.startswith("0x"):
            private_key = f"0x{private_key}"
        session_addr = acct.address.lower()
        key_id = ""
        encrypted = encrypt_private_key(private_key)

    if expires_at is None:
        expires_at = datetime.now(UTC) + timedelta(days=DEFAULT_GRANT_DAYS)

    # Another prepare (a double click, a second tab) may have stored its key while the
    # signer made ours. The row is locked for the write; if it no longer holds the key
    # this prepare started from, the other prepare wins and our new key is disabled.
    lost_key_id = ""
    old_key_id = ""
    with transaction.atomic():
        current = (
            PublishAutomationGrant.objects.on_this_chain()
            .select_for_update()
            .filter(wallet_address=wallet_n)
            .first()
        )
        if current is None:
            try:
                with transaction.atomic():
                    grant = PublishAutomationGrant.objects.create(
                        wallet_address=wallet_n,
                        managed_address=managed_n,
                        session_key_address=session_addr,
                        session_key_private_key_encrypted=encrypted,
                        key_id=key_id,
                        authorization_uid="",
                        executor_address=executor_n,
                        expires_at=expires_at,
                        status=PublishAutomationGrant.Status.PENDING_ENROLL,
                    )
            except IntegrityError:
                lost_key_id = key_id
                grant = PublishAutomationGrant.objects.on_this_chain().get(
                    wallet_address=wallet_n,
                )
        elif not _same_key(existing, current):
            lost_key_id = key_id
            grant = current
        else:
            grant = current
            old_key_id = grant.key_id
            grant.managed_address = managed_n
            grant.session_key_address = session_addr
            grant.session_key_private_key_encrypted = encrypted
            grant.key_id = key_id
            grant.authorization_uid = ""
            grant.executor_address = executor_n
            grant.expires_at = expires_at
            grant.status = PublishAutomationGrant.Status.PENDING_ENROLL
            grant.save()
    # After the new key is stored: a failure here leaves the grant on the new key.
    if old_key_id and old_key_id != key_id:
        _disable_kms_key(old_key_id)
    _disable_kms_key(lost_key_id)
    return grant


def _same_key(
    before: PublishAutomationGrant | None,
    now: PublishAutomationGrant,
) -> bool:
    """Whether the row still holds the key a prepare read before calling the signer."""
    return (
        before is not None
        and before.session_key_address == now.session_key_address
        and before.key_id == now.key_id
    )


# The tab confirms after its enrollment lands, so the key is on chain by then; the wait
# covers an RPC node a few blocks behind.
RECHECK_DELAY_SECONDS = 15


def _queue_recheck(removal_id: int) -> None:
    """The refused tab may have put the key back: read the chain, reopen if so."""
    from permapress_api.auto_publish.tasks import recheck_removed_key  # noqa: PLC0415

    transaction.on_commit(
        lambda: recheck_removed_key.apply_async(
            args=[removal_id],
            countdown=RECHECK_DELAY_SECONDS,
        ),
    )


def confirm_grant(
    *,
    wallet: str,
    session_key_address: str,
    authorization_uid: str,
) -> PublishAutomationGrant:
    grant = get_grant_for_wallet(wallet)
    if grant is None:
        msg = "No automation grant to confirm"
        raise LookupError(msg)
    if grant.session_key_address.lower() != session_key_address.strip().lower():
        msg = "sessionKeyAddress mismatch"
        raise ValueError(msg)
    uid = authorization_uid.strip()
    if not uid.startswith("0x") or len(uid) < MIN_AUTHORIZATION_UID_LEN:
        msg = "Invalid authorizationUid"
        raise ValueError(msg)
    # A tab mid-enrollment when the key was revoked (0301) must not bring it back.
    key = grant.session_key_address.lower()
    removal = SessionKeyRemoval.objects.filter(
        chain_id=grant.chain_id,
        session_key_address=key,
    ).first()
    if removal is not None:
        if removal.closed_at is not None:
            _queue_recheck(removal.pk)
        raise GrantRefusedError(KEY_TURNED_OFF)
    # Conditional, so a revoke between the read and this write still wins.
    now = timezone.now()
    updated = (
        PublishAutomationGrant.objects.filter(pk=grant.pk, session_key_address=key)
        .exclude(status=PublishAutomationGrant.Status.REVOKED)
        .update(
            authorization_uid=uid,
            status=PublishAutomationGrant.Status.ACTIVE,
            updated_at=now,
        )
    )
    if not updated:
        raise GrantRefusedError(KEY_TURNED_OFF)
    grant.refresh_from_db()
    return grant


def revoke_grant_local(*, wallet: str) -> PublishAutomationGrant | None:
    grant = get_grant_for_wallet(wallet)
    if grant is None:
        return None
    grant.status = PublishAutomationGrant.Status.REVOKED
    grant.save(update_fields=["status", "updated_at"])
    _disable_kms_key(grant.key_id)
    return grant


def revoke_for_exposure(
    grant: PublishAutomationGrant,
    *,
    opened_by: str,
    reason: str = "",
) -> SessionKeyRemoval | None:
    """
    The server stops using the grant's key and asks the owner to remove it (0301): opens
    the record, revokes the grant and turns off the wallet's pipelines on its chain.
    """
    with transaction.atomic():
        removal = open_removal(grant, opened_by=opened_by, reason=reason)
        # Only the feeds this turns off say so: one already off keeps its reason (0313).
        FeedPipeline.objects.filter(
            wallet_address=grant.wallet_address,
            chain_id=grant.chain_id,
            enabled=True,
        ).update(
            enabled=False,
            off_reason=OFF_KEY_EXPOSED,
            turned_off_at=timezone.now(),
        )
        if grant.status != PublishAutomationGrant.Status.REVOKED:
            grant.status = PublishAutomationGrant.Status.REVOKED
            grant.save(update_fields=["status", "updated_at"])
    _disable_kms_key(grant.key_id)
    return removal


def decrypted_session_key(grant: PublishAutomationGrant) -> str:
    """A local grant's private key. A KMS grant has none (mark_grants_compromised)."""
    return decrypt_private_key(grant.session_key_private_key_encrypted)


def session_key_for_publish(grant: PublishAutomationGrant) -> dict[str, Any]:
    """
    The session key as feed-publish's /publish and /anchor take it: the signer's key
    reference for a KMS grant, else the decrypted private key.
    """
    if grant.key_id:
        return {
            "sessionKey": {
                "keyId": grant.key_id,
                "address": grant.session_key_address,
            },
        }
    return {"sessionKeyPrivateKey": decrypted_session_key(grant)}
