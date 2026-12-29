from django.urls import path

from permapress_api.uploads.views import PublishAllowanceView
from permapress_api.uploads.views import PublishPassView
from permapress_api.uploads.views import ReserveUploadView
from permapress_api.uploads.views import SettleUploadView

app_name = "uploads"

urlpatterns = [
    path("api/publish/passes", PublishPassView.as_view(), name="passes"),
    path("api/publish/allowance", PublishAllowanceView.as_view(), name="allowance"),
    path("internal/uploads/reserve", ReserveUploadView.as_view(), name="reserve"),
    path(
        "internal/uploads/<uuid:charge_id>/settle",
        SettleUploadView.as_view(),
        name="settle",
    ),
]
