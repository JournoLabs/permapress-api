from django.urls import path

from permapress_api.ops_auth.views import AdminForwardAuthView

app_name = "ops_auth"

urlpatterns = [
    path(
        "internal/admin/",
        AdminForwardAuthView.as_view(),
        name="forward-auth-admin",
    ),
]
