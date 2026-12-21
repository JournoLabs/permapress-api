from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.urls import include
from django.urls import path
from django.views import defaults as default_views
from django.views.generic import RedirectView
from drf_spectacular.views import SpectacularAPIView
from drf_spectacular.views import SpectacularSwaggerView
from rest_framework.authtoken.views import obtain_auth_token

from permapress_api.ops_auth.admin_login import AdminLoginView

urlpatterns = [
    # No public site — send bare host to admin (login if anonymous)
    path(
        "",
        RedirectView.as_view(pattern_name="admin:index", permanent=False),
        name="home",
    ),
    # Must precede admin.site.urls so ForwardAuth next= redirects land here
    path(
        f"{settings.ADMIN_URL}login/",
        AdminLoginView.as_view(),
        name="admin_login",
    ),
    # Staff email gallery (inherits secret ADMIN_URL prefix in production)
    path(
        f"{settings.ADMIN_URL}email-templates/",
        include("permapress_api.emails.urls"),
    ),
    # Support mode entry points from the pipeline admin (0219)
    path(
        f"{settings.ADMIN_URL}support/",
        include("permapress_api.auto_publish.support_urls"),
    ),
    # Django Admin, use {% url 'admin:index' %}
    path(settings.ADMIN_URL, admin.site.urls),
    # Traefik ForwardAuth (ops: Flower / dashboard) — not wallet SIWE
    path("api/auth/", include("permapress_api.ops_auth.urls")),
    # Billing: SIWE auth + Stripe (path parity with Bun billing-api)
    path("", include("permapress_api.billing.urls")),
    # Private beta invite unlock
    path("", include("permapress_api.beta.urls")),
    # Premium RSS feed map pipelines
    path("", include("permapress_api.auto_publish.urls")),
    # Re-publish: an author's back catalogue, read from their site
    path("", include("permapress_api.auto_publish.site_migration.api_urls")),
    # Short @ addresses for a Premium account's pages (permapress 0281)
    path("", include("permapress_api.handles.urls")),
    # The page a notification's unsubscribe link opens (0223)
    path("notifications/", include("permapress_api.auto_publish.notifications_urls")),
    # Media files
    *static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT),
]
if settings.DEBUG:
    # Static file serving when using Gunicorn + Uvicorn for local web socket development
    urlpatterns += staticfiles_urlpatterns()

# API URLS
urlpatterns += [
    # API base url
    path("api/", include("config.api_router")),
    # DRF auth token
    path("api/auth-token/", obtain_auth_token, name="obtain_auth_token"),
    path("api/schema/", SpectacularAPIView.as_view(), name="api-schema"),
    path(
        "api/docs/",
        SpectacularSwaggerView.as_view(url_name="api-schema"),
        name="api-docs",
    ),
]

if settings.DEBUG:
    # This allows the error pages to be debugged during development, just visit
    # these url in browser to see how these error pages look like.
    urlpatterns += [
        path(
            "400/",
            default_views.bad_request,
            kwargs={"exception": Exception("Bad Request!")},
        ),
        path(
            "403/",
            default_views.permission_denied,
            kwargs={"exception": Exception("Permission Denied")},
        ),
        path(
            "404/",
            default_views.page_not_found,
            kwargs={"exception": Exception("Page not Found")},
        ),
        path("500/", default_views.server_error),
    ]
    if "debug_toolbar" in settings.INSTALLED_APPS:
        import debug_toolbar

        urlpatterns = [
            path("__debug__/", include(debug_toolbar.urls)),
            *urlpatterns,
        ]
