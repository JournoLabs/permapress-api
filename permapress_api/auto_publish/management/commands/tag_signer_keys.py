"""
Tag each KMS session key with its grant's managed address (permapress 0319).

Keys made before the key signer's /keys took managedAddress have no such tag. Every
deploy runs this (deploy_setup), for each grant on this chain that has a key_id and
isn't revoked. It is idempotent: the signer answers 204 for a key already tagged with
the same address. A key tagged with another address is logged as an error and left
alone. A signer without /keys/tag (its stack not yet updated) is logged and the rest
skipped, so the Django deploy doesn't depend on the order of the two deploys. Nothing
here fails the deploy.

Goes from SETUP_COMMANDS once both signer stacks refuse bare hashes (phase 4 of the
signer policy plan).
"""

from __future__ import annotations

import logging

from django.core.management.base import BaseCommand

from permapress_api.auto_publish import key_signer
from permapress_api.auto_publish.models import PublishAutomationGrant

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Tag each signer-held session key with its grant's managed address."

    def handle(self, *args, **options) -> None:
        if not key_signer.enabled():
            self.stdout.write("Key signer off (KEY_SIGNER_URL unset): nothing to tag.")
            return
        grants = (
            PublishAutomationGrant.objects.on_this_chain()
            .exclude(key_id="")
            .exclude(status=PublishAutomationGrant.Status.REVOKED)
            .order_by("pk")
        )
        done = failed = 0
        for grant in grants:
            try:
                key_signer.tag_key(grant.key_id, grant.managed_address)
            except key_signer.TagRouteMissingError:
                logger.warning(
                    "key signer: no /keys/tag yet; tagging skipped until its stack "
                    "is updated",
                )
                self.stdout.write("Key signer has no /keys/tag yet: skipped.")
                return
            except key_signer.AlreadyTaggedError:
                logger.exception(
                    "key signer: key %s of grant %s names another managed account "
                    "than %s; left alone",
                    grant.key_id,
                    grant.pk,
                    grant.managed_address,
                )
                failed += 1
            except key_signer.KeySignerError:
                logger.exception(
                    "key signer: couldn't tag key %s of grant %s; the next deploy "
                    "tries again",
                    grant.key_id,
                    grant.pk,
                )
                failed += 1
            else:
                done += 1
        self.stdout.write(f"Tagged {done} signer keys; {failed} not tagged.")
