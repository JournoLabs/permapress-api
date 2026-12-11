from django.urls import path

from permapress_api.handles.views import HandleCheckView
from permapress_api.handles.views import HandleDetailView
from permapress_api.handles.views import HandleListView
from permapress_api.handles.views import HandleResolveView
from permapress_api.handles.views import HandleRetireView

urlpatterns = [
    path("api/handles", HandleListView.as_view(), name="handles"),
    # Before <handle>; "check" is reserved, so no handle shadows it.
    path("api/handles/check", HandleCheckView.as_view(), name="handles-check"),
    path("api/handles/<str:handle>", HandleDetailView.as_view(), name="handles-detail"),
    path(
        "api/handles/<str:handle>/resolve",
        HandleResolveView.as_view(),
        name="handles-resolve",
    ),
    path(
        "api/handles/<str:handle>/retire",
        HandleRetireView.as_view(),
        name="handles-retire",
    ),
]
