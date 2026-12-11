from __future__ import annotations

from django.db import models
from django.utils import timezone

from permapress_api.auto_publish.models import current_chain_id


class Handle(models.Model):
    """
    A short address an account holds, ``/@{handle}``, opening one of its pages
    (permapress 0281). Never deleted once its first minute is up, so a handle is
    never given to another account (0283); a retired row stays. A superuser may
    delete a row that shouldn't exist in Django Admin (0306).
    """

    SCHEMAS = (
        ("identity", "identity"),
        ("publication", "publication"),
        ("portfolio", "portfolio"),
    )
    # Premium's one included claim, or bought for a one-time price (permapress 0303).
    KINDS = (("included", "included"), ("bought", "bought"))

    handle = models.CharField(max_length=30, primary_key=True)
    wallet_address = models.CharField(max_length=42, db_index=True)
    # The chain the target seed lives on. A fork shares its parent's uids (0156),
    # so resolve answers only for this deployment's chain.
    chain_id = models.PositiveBigIntegerField(default=current_chain_id)
    seed_uid = models.CharField(max_length=66)
    schema = models.CharField(max_length=16, choices=SCHEMAS)
    kind = models.CharField(max_length=16, choices=KINDS, default="included")
    claimed_at = models.DateTimeField(default=timezone.now)
    pointed_at = models.DateTimeField(default=timezone.now)
    retired_at = models.DateTimeField(blank=True, null=True)
    # The Stripe PaymentIntent that bought it, so a refund or a lost dispute can
    # retire it. Empty on the included handle.
    payment_intent = models.CharField(
        max_length=255,
        blank=True,
        default="",
        db_index=True,
    )

    class Meta:
        verbose_name = "handle"
        verbose_name_plural = "handles"
        ordering = ("claimed_at",)

    def __str__(self) -> str:
        return f"@{self.handle}"


class HandleChange(models.Model):
    """
    A change of the page a handle opens. Three counted changes in any 365 days
    (permapress 0303); an Undo inside its minute and a move away from a page that
    went away are kept uncounted.
    """

    handle = models.ForeignKey(Handle, on_delete=models.CASCADE, related_name="changes")
    changed_at = models.DateTimeField(default=timezone.now)
    from_seed_uid = models.CharField(max_length=66)
    to_seed_uid = models.CharField(max_length=66)
    counted = models.BooleanField(default=True)

    class Meta:
        verbose_name = "handle change"
        verbose_name_plural = "handle changes"
        ordering = ("changed_at",)

    def __str__(self) -> str:
        return f"@{self.handle_id} at {self.changed_at:%Y-%m-%d}"


class HandleReservation(models.Model):
    """A handle support holds back for a trademark or impersonation claim (0283)."""

    handle = models.CharField(max_length=30, unique=True)
    reason = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = "handle reservation"
        verbose_name_plural = "handle reservations"

    def __str__(self) -> str:
        return f"@{self.handle}"

    def save(self, *args, **kwargs):
        self.handle = self.handle.strip().lower()
        super().save(*args, **kwargs)
