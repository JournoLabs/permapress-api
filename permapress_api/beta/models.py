from __future__ import annotations

import uuid

from django.db import models


class BetaInvite(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    code_hash = models.CharField(max_length=64, unique=True)
    # Plaintext for ops/admin (beta UI unlock only). Redeem still uses code_hash.
    code = models.CharField(max_length=32, blank=True, default="")
    label = models.CharField(max_length=255, blank=True, default="")
    email = models.EmailField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(blank=True, null=True)
    redeemed_at = models.DateTimeField(blank=True, null=True)
    revoked_at = models.DateTimeField(blank=True, null=True)
    emailed_at = models.DateTimeField(blank=True, null=True)

    class Meta:
        verbose_name = "beta invite"
        verbose_name_plural = "beta invites"
        ordering = ("-created_at",)

    def __str__(self) -> str:
        note = self.label or self.email or str(self.id)
        return f"BetaInvite({note})"
