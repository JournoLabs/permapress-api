from django.db import models
from django.utils import timezone


class Customer(models.Model):
    wallet_address = models.CharField(max_length=42, primary_key=True)
    stripe_customer_id = models.CharField(max_length=255, unique=True)

    class Meta:
        verbose_name = "customer"
        verbose_name_plural = "customers"

    def __str__(self) -> str:
        return f"{self.wallet_address} → {self.stripe_customer_id}"


class Subscription(models.Model):
    wallet_address = models.CharField(max_length=42, primary_key=True)
    stripe_customer_id = models.CharField(max_length=255)
    stripe_subscription_id = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=64)
    current_period_end = models.BigIntegerField(blank=True, null=True)
    cancel_at_period_end = models.BooleanField(default=False)
    updated_at = models.BigIntegerField()

    class Meta:
        verbose_name = "subscription"
        verbose_name_plural = "subscriptions"

    def __str__(self) -> str:
        return f"{self.wallet_address} ({self.status})"

    def save(self, *args, **kwargs):
        self.updated_at = int(timezone.now().timestamp())
        super().save(*args, **kwargs)


class StripeEvent(models.Model):
    id = models.CharField(max_length=255, primary_key=True)

    class Meta:
        verbose_name = "stripe event"
        verbose_name_plural = "stripe events"

    def __str__(self) -> str:
        return self.id
