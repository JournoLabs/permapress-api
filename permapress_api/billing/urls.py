from django.urls import path

from permapress_api.billing.views import AuthLoginView
from permapress_api.billing.views import AuthPayloadView
from permapress_api.billing.views import BillingCheckoutView
from permapress_api.billing.views import BillingPortalView
from permapress_api.billing.views import BillingStatusView
from permapress_api.billing.views import HealthView
from permapress_api.billing.views import StripeWebhookView
from permapress_api.billing.views import TesterFeaturesView

app_name = "billing"

urlpatterns = [
    path("health", HealthView.as_view(), name="health"),
    # /health under /api/, for the SPA's /api/* proxy and the CORS rule.
    path("api/version", HealthView.as_view(), name="version"),
    path("api/auth/payload", AuthPayloadView.as_view(), name="auth-payload"),
    path("api/auth/login", AuthLoginView.as_view(), name="auth-login"),
    path("api/auth/features", TesterFeaturesView.as_view(), name="auth-features"),
    path("api/billing/status", BillingStatusView.as_view(), name="billing-status"),
    path(
        "api/billing/checkout",
        BillingCheckoutView.as_view(),
        name="billing-checkout",
    ),
    path("api/billing/portal", BillingPortalView.as_view(), name="billing-portal"),
    path("api/webhooks/stripe", StripeWebhookView.as_view(), name="stripe-webhook"),
]
