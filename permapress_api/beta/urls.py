from django.urls import path

from permapress_api.beta.views import BetaRedeemView
from permapress_api.beta.views import BetaStatusView

urlpatterns = [
    path("api/beta/redeem", BetaRedeemView.as_view(), name="beta-redeem"),
    path("api/beta/status", BetaStatusView.as_view(), name="beta-status"),
]
