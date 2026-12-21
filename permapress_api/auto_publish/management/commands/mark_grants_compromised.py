"""Revoke every automation grant whose session key this server can't decrypt.

After a breach the automation keys are rotated (AUTOMATION_KEY_SECRET, or
DJANGO_SECRET_KEY while that is unset), so every key stored before the rotation stops
decrypting. Whoever had the old secret and the database could read those keys, and
they stay authorized on chain until each owner revokes them in their wallet or they
expire.

This command marks each such grant revoked, turns off that wallet's pipelines, and opens
a SessionKeyRemoval for its key, so the owner sees a notice to remove it on chain
(permapress 0301). The record keeps the old key's address when the owner enrolls again.
It also prints one JSON line per grant with those addresses.

Grants whose key still decrypts are left alone, so running it again later touches
nothing new. So are grants whose key the key signer holds in KMS (key_id): they have
nothing here to decrypt, and a breach of this box exposes none of them.
"""

from __future__ import annotations

import json

from cryptography.fernet import InvalidToken
from django.core.management.base import BaseCommand

from permapress_api.auto_publish.grants import decrypted_session_key
from permapress_api.auto_publish.grants import revoke_for_exposure
from permapress_api.auto_publish.models import PublishAutomationGrant


def _decrypts(grant: PublishAutomationGrant) -> bool:
    try:
        decrypted_session_key(grant)
    except InvalidToken:
        return False
    return True


class Command(BaseCommand):
    help = (
        "Revoke grants whose session key no longer decrypts, turn off their wallets' "
        "pipelines, and print the on-chain details owners need to revoke the old keys."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Print the grants that would be revoked and change nothing.",
        )

    def handle(self, *args, **options) -> None:
        dry_run = options["dry_run"]
        found = 0
        # Every chain: the rotated secret makes every stored key unreadable on this
        # box, whatever chain it was enrolled on.
        for grant in PublishAutomationGrant.objects.order_by("id").iterator():
            if grant.key_id or _decrypts(grant):
                continue
            found += 1
            expires = grant.expires_at.isoformat() if grant.expires_at else None
            self.stdout.write(
                json.dumps(
                    {
                        "wallet": grant.wallet_address,
                        "chainId": grant.chain_id,
                        "managedAddress": grant.managed_address,
                        "sessionKeyAddress": grant.session_key_address,
                        "authorizationUid": grant.authorization_uid or None,
                        "executorAddress": grant.executor_address or None,
                        "expiresAt": expires,
                        "statusBefore": grant.status,
                    },
                ),
            )
            if dry_run:
                continue
            revoke_for_exposure(
                grant,
                opened_by="incident",
                reason="Session key no longer decrypts",
            )
        verb = "would be revoked" if dry_run else "revoked"
        style = self.style.WARNING if found else self.style.SUCCESS
        self.stderr.write(style(f"{found} grant(s) with an unreadable key {verb}."))
