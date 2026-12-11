from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth.views import LoginView
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme


class AdminLoginView(LoginView):
    """
    Admin login that honors absolute next= URLs on permapress.xyz hosts
    (so ForwardAuth can return users to Flower / Traefik dashboard).
    """

    template_name = "admin/login.html"

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context["app_path"] = self.request.path
        context["is_popup"] = False
        context["is_nav_sidebar_enabled"] = False
        context["subtitle"] = "Log in"
        if self.request.user.is_authenticated:
            context["username"] = self.request.user.get_username()
        return context

    def get_success_url(self):
        next_url = self.request.POST.get("next") or self.request.GET.get("next")
        if next_url and self._allowed_next(next_url):
            return next_url
        return reverse("admin:index")

    def _allowed_next(self, next_url: str) -> bool:
        if next_url.startswith("/"):
            # Same-origin path only: rejects //host and /\host (browsers read
            # the backslash as a slash).
            return url_has_allowed_host_and_scheme(next_url, allowed_hosts=None)
        if not next_url.startswith("http"):
            return False
        allowed = settings.FORWARD_AUTH_ALLOWED_NEXT_DOMAINS
        try:
            parts = urlsplit(next_url)
        except ValueError:
            return False
        host = parts.hostname or ""
        domain = next(
            (d for d in allowed if host == d or host.endswith(f".{d}")),
            None,
        )
        if domain is None:
            return False
        # Django's check catches what urlsplit lets through (control
        # characters, backslash tricks); https is required except on localhost.
        if not url_has_allowed_host_and_scheme(
            next_url,
            allowed_hosts={parts.netloc},
            require_https=domain != "localhost",
        ):
            return False
        admin_url = settings.ADMIN_URL
        login_markers = (
            f"{admin_url}login",
            f"/{admin_url}login",
        )
        return not any(marker in next_url for marker in login_markers)
