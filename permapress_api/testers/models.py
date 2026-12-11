"""Testers: wallets a tester-only flag is on for (permapress 0305)."""

from __future__ import annotations

from django.db import models


class Tester(models.Model):
    """
    A wallet staff tick features for. The wallet is the one the tester signs in with
    (the billing JWT's ``sub``), stored lowercase. Nothing else about the tester is
    kept, and nothing records what they saw.
    """

    wallet_address = models.CharField(max_length=42, unique=True)
    label = models.CharField(max_length=255, blank=True)
    features = models.JSONField(default=list, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ("label", "wallet_address")

    def __str__(self) -> str:
        return f"{self.label or self.wallet_address}"

    def save(self, *args, **kwargs) -> None:
        # Lookups compare lowercase, so a row made outside Admin is stored that way.
        self.wallet_address = self.wallet_address.strip().lower()
        super().save(*args, **kwargs)
