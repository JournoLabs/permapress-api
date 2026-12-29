"""Upload passes, and what each wallet's uploads count for (permapress 0354)."""

from __future__ import annotations

import uuid

from django.db import models


class PublishPass(models.Model):
    """
    What lets one publish upload through our gateway. Seed keeps the token with the
    run, so it lives long enough for a retry days later. Only its hash is here.
    """

    token_hash = models.CharField(max_length=64, unique=True)
    wallet = models.CharField(max_length=42, db_index=True)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()

    class Meta:
        verbose_name_plural = "publish passes"

    def __str__(self) -> str:
        return f"{self.wallet} until {self.expires_at:%Y-%m-%d}"


class UploadCharge(models.Model):
    """One upload counted against its wallet's allowance."""

    class State(models.TextChoices):
        # Counts: the upload is on its way, or nobody heard how it ended.
        RESERVED = "reserved", "Reserved"
        STORED = "stored", "Stored"
        # The gateway refused it, so it doesn't count.
        REFUSED = "refused", "Refused"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    publish_pass = models.ForeignKey(PublishPass, null=True, on_delete=models.SET_NULL)
    wallet = models.CharField(max_length=42)
    bytes = models.BigIntegerField()
    # What it counts for: `bytes`, or the least an upload counts for.
    charged_bytes = models.BigIntegerField()
    # Counts toward the limit wallets without Premium share.
    shared = models.BooleanField()
    state = models.CharField(
        max_length=16,
        choices=State.choices,
        default=State.RESERVED,
    )
    created_at = models.DateTimeField()

    class Meta:
        ordering = ("-created_at",)
        indexes = [
            models.Index(fields=["wallet", "created_at"], name="upload_wallet_created"),
            models.Index(fields=["shared", "created_at"], name="upload_shared_created"),
        ]

    def __str__(self) -> str:
        return f"{self.wallet}: {self.charged_bytes} bytes ({self.state})"


class AllowanceOverride(models.Model):
    """A limit staff set for one wallet, in place of the usual one."""

    wallet = models.CharField(max_length=42, primary_key=True)
    limit_bytes = models.BigIntegerField()
    reason = models.CharField(max_length=255)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:
        return f"{self.wallet}: {self.limit_bytes} bytes"

    def save(self, *args, **kwargs) -> None:
        # Lookups compare lowercase.
        self.wallet = self.wallet.strip().lower()
        super().save(*args, **kwargs)
