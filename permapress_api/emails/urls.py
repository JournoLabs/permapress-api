from django.urls import path

from permapress_api.emails.views import EmailTemplateDetailView
from permapress_api.emails.views import EmailTemplateListView

app_name = "emails"

urlpatterns = [
    path(
        "",
        EmailTemplateListView.as_view(),
        name="gallery-list",
    ),
    path(
        "<slug:slug>/",
        EmailTemplateDetailView.as_view(),
        name="gallery-detail",
    ),
]
