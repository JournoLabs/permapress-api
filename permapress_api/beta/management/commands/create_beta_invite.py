"""Create a beta invite and print the plaintext code once."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from permapress_api.beta.services import InviteEmailError
from permapress_api.beta.services import create_invite
from permapress_api.beta.services import maybe_send_invite_email


class Command(BaseCommand):
    help = "Create a private beta invite and print the plaintext code once."

    def add_arguments(self, parser) -> None:
        parser.add_argument("--email", default="", help="Optional applicant email")
        parser.add_argument("--label", default="", help="Optional ops note")
        parser.add_argument(
            "--expires-at",
            default="",
            help="Optional ISO-8601 expiry (e.g. 2026-12-31T00:00:00Z)",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        expires_at = None
        raw_expires = options.get("expires_at") or ""
        if raw_expires:
            expires_at = parse_datetime(raw_expires)
            if expires_at is None:
                msg = f"Invalid --expires-at value: {raw_expires!r}"
                raise CommandError(msg)
            if timezone.is_naive(expires_at):
                expires_at = timezone.make_aware(
                    expires_at,
                    timezone.get_current_timezone(),
                )

        invite, plaintext = create_invite(
            label=options.get("label") or "",
            email=options.get("email") or "",
            expires_at=expires_at,
        )
        self.stdout.write(self.style.SUCCESS(f"Created invite {invite.id}"))
        self.stdout.write(f"code={plaintext}")
        if isinstance(expires_at, datetime):
            self.stdout.write(f"expires_at={expires_at.isoformat()}")

        try:
            sent = maybe_send_invite_email(invite, plaintext)
        except InviteEmailError as exc:
            self.stderr.write(self.style.ERROR(str(exc)))
            return
        if sent:
            self.stdout.write(self.style.SUCCESS(f"emailed={invite.email}"))
