from django.contrib import admin

from permapress_api.billing.models import Customer
from permapress_api.billing.models import StripeEvent
from permapress_api.billing.models import Subscription


@admin.register(Customer)
class CustomerAdmin(admin.ModelAdmin):
    list_display = ("wallet_address", "stripe_customer_id")
    search_fields = ("wallet_address", "stripe_customer_id")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = (
        "wallet_address",
        "status",
        "stripe_subscription_id",
        "cancel_at_period_end",
        "updated_at",
    )
    list_filter = ("status", "cancel_at_period_end")
    search_fields = ("wallet_address", "stripe_customer_id", "stripe_subscription_id")


@admin.register(StripeEvent)
class StripeEventAdmin(admin.ModelAdmin):
    list_display = ("id",)
    search_fields = ("id",)
