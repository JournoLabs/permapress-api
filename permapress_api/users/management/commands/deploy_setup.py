"""
Idempotent setup every deploy runs after `migrate` (scripts/update.sh and
the boot script).

Deploys are hands-off: nothing a feature needs may depend on someone running a
command on the box. Add each new setup command to SETUP_COMMANDS, and make it
safe to run on every deploy.
"""

from __future__ import annotations

from django.core.management import call_command
from django.core.management.base import BaseCommand

SETUP_COMMANDS = (
    # Beat polls Auto-publish feeds only once this PeriodicTask exists.
    "setup_feed_poll_schedule",
    # Beat retries each sealed run's preserved copy (permapress 0264).
    "setup_anchor_schedule",
    # Beat starts each approved Re-publish post, one at a time, after live feeds.
    "setup_migration_queue_schedule",
    # Beat settles the runs a dead worker left, or queues them again.
    "setup_run_sweep_schedule",
    # Each signer-held session key names its managed account (permapress 0319).
    # Remove once both signer stacks refuse bare hashes.
    "tag_signer_keys",
)


class Command(BaseCommand):
    help = "Run every idempotent setup command a deploy needs (after migrate)."

    def handle(self, *args, **options) -> None:
        for name in SETUP_COMMANDS:
            self.stdout.write(f"=== {name} ===")
            call_command(name, stdout=self.stdout, stderr=self.stderr)
