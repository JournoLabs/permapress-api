"""Keys the owner must remove from their account (permapress 0301)."""

from __future__ import annotations

from typing import Any

from django.utils import timezone
from eth_abi import encode

from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.chain_rpc import decode
from permapress_api.chain_rpc import eth_call
from permapress_api.chain_rpc import eth_get_code
from permapress_api.chain_rpc import selector


def key_is_active(managed_address: str, session_key_address: str) -> bool:
    """
    Whether the session key is still an active signer on the managed account, as Seed's
    ``isAutomationSessionActive`` reads it. An account with no code has no keys.
    Raises ``ChainUnavailableError`` when either read fails.
    """
    if not eth_get_code(managed_address):
        return False
    data = selector("isActiveSigner(address)") + encode(
        ["address"],
        [session_key_address],
    )
    (active,) = decode(["bool"], eth_call(managed_address, data))
    return bool(active)


def open_removal(
    grant: PublishAutomationGrant,
    *,
    opened_by: str,
    reason: str = "",
) -> SessionKeyRemoval | None:
    """
    Open a record for the grant's current key: the one already open, a closed one
    opened again, or a new one. None when the grant has no key. Writes the grant's own
    chain, whatever this deployment's.
    """
    if not grant.session_key_address:
        return None
    removal, created = SessionKeyRemoval.objects.get_or_create(
        chain_id=grant.chain_id,
        managed_address=grant.managed_address.lower(),
        session_key_address=grant.session_key_address.lower(),
        defaults={
            "wallet_address": grant.wallet_address.lower(),
            "authorization_uid": grant.authorization_uid,
            "expires_at": grant.expires_at,
            "opened_by": opened_by,
            "reason": reason,
        },
    )
    if not created and removal.closed_at is not None:
        # Closed earlier, e.g. `gone` before an enrollment installed it: open it again.
        # The owner's removal revoked the record's uid, and Seed's next removal would
        # revoke it again and fail, so a removed key reopens without it.
        revoked = (
            removal.closed_how == SessionKeyRemoval.ClosedHow.REMOVED
            and removal.authorization_uid == grant.authorization_uid
        )
        removal.authorization_uid = "" if revoked else grant.authorization_uid
        removal.expires_at = grant.expires_at
        removal.opened_by = opened_by
        removal.reason = reason
        removal.opened_at = timezone.now()
        removal.closed_at = None
        removal.closed_how = ""
        removal.save()
    return removal


def _close(removal: SessionKeyRemoval, how: str) -> None:
    """Close the record unless something else already did; the first close stands."""
    now = timezone.now()
    SessionKeyRemoval.objects.filter(pk=removal.pk, closed_at__isnull=True).update(
        closed_at=now,
        closed_how=how,
    )
    removal.refresh_from_db(fields=["closed_at", "closed_how"])


def reopen_if_reinstalled(removal: SessionKeyRemoval) -> bool:
    """
    A closed record whose key is back on the account, put there by a tab that was
    mid-enrollment when the key was revoked: open it again so the owner is asked to
    remove it. Keeps who opened it and why. Clears the authorization uid: the one on
    record may already be revoked, and the tab's new one is only the client's word.
    Without a uid the owner's removal takes the key off the account. Raises
    ``ChainUnavailableError`` when the read fails.
    """
    if removal.closed_at is None:
        return False
    if not key_is_active(removal.managed_address, removal.session_key_address):
        return False
    grant = PublishAutomationGrant.objects.filter(
        chain_id=removal.chain_id,
        wallet_address=removal.wallet_address,
        session_key_address=removal.session_key_address,
    ).first()
    reopened = SessionKeyRemoval.objects.filter(
        pk=removal.pk,
        closed_at__isnull=False,
    ).update(
        authorization_uid="",
        expires_at=grant.expires_at if grant else None,
        opened_at=timezone.now(),
        closed_at=None,
        closed_how="",
    )
    removal.refresh_from_db()
    return bool(reopened)


def refresh_open(wallet: str) -> list[tuple[SessionKeyRemoval, bool]]:
    """
    The wallet's open records on this chain, oldest first, each with whether the chain
    was read. Closes the ones past their expiry (no read) and the ones the chain shows
    gone. A record whose read fails stays open and comes back unchecked.
    """
    now = timezone.now()
    out: list[tuple[SessionKeyRemoval, bool]] = []
    open_rows = SessionKeyRemoval.objects.on_this_chain().filter(
        wallet_address=wallet.strip().lower(),
        closed_at__isnull=True,
    )
    for removal in open_rows.order_by("opened_at", "id"):
        if removal.expires_at is not None and removal.expires_at <= now:
            _close(removal, SessionKeyRemoval.ClosedHow.EXPIRED)
            continue
        try:
            active = key_is_active(removal.managed_address, removal.session_key_address)
        except ChainUnavailableError:
            out.append((removal, False))
            continue
        if active:
            out.append((removal, True))
        else:
            _close(removal, SessionKeyRemoval.ClosedHow.GONE)
    return out


def check_removal(removal: SessionKeyRemoval) -> bool:
    """
    After the owner's button: close the record ``removed`` when the chain shows the key
    gone. Raises ``ChainUnavailableError`` when the read fails.
    """
    if key_is_active(removal.managed_address, removal.session_key_address):
        return False
    _close(removal, SessionKeyRemoval.ClosedHow.REMOVED)
    return True


def removal_to_dict(removal: SessionKeyRemoval, *, checked: bool) -> dict[str, Any]:
    expires = removal.expires_at.isoformat() if removal.expires_at else None
    return {
        "id": removal.pk,
        "managedAddress": removal.managed_address,
        "sessionKeyAddress": removal.session_key_address,
        "authorizationUid": removal.authorization_uid or None,
        "expiresAt": expires,
        "checked": checked,
    }
