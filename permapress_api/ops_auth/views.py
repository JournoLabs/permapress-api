"""Traefik ForwardAuth endpoints for ops surfaces (Flower, Traefik dashboard)."""

from __future__ import annotations

import logging
from urllib.parse import urlencode
from urllib.parse import urlparse
from urllib.parse import urlunparse

from django.conf import settings
from django.http import HttpResponse
from django.http import HttpResponseRedirect
from django.urls import reverse
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny
from rest_framework.views import APIView

logger = logging.getLogger(__name__)

WEBSOCKET_TO_HTTP = {"ws": "http", "wss": "https"}


class AdminForwardAuthView(APIView):
    """
    Traefik ForwardAuth endpoint for the ops surfaces.

    Staff session → 200 + identity headers.
    Otherwise → 302 to Django admin login with next= original URL.
    """

    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request, *args, **kwargs):
        return self._handle_auth_request(request)

    def post(self, request, *args, **kwargs):
        return self._handle_auth_request(request)

    def head(self, request, *args, **kwargs):
        response = self.get(request, *args, **kwargs)
        response.content = b""
        return response

    def _handle_auth_request(self, request):
        user = request.user
        if not user.is_authenticated:
            return self._redirect_to_login(request)

        if not user.is_staff:
            logger.warning(
                "Non-staff user %s attempted ForwardAuth admin access",
                user.get_username(),
            )
            return self._redirect_to_login(request)

        response = HttpResponse("OK", content_type="text/plain")
        response["X-Forwarded-User"] = user.get_username()
        response["X-Forwarded-Email"] = getattr(user, "email", "") or ""
        response["X-Forwarded-User-ID"] = str(user.pk)
        response["X-Forwarded-Is-Staff"] = "true"
        if user.is_superuser:
            response["X-Forwarded-Is-Superuser"] = "true"
        response["X-Forwarded-Admin"] = "true"
        return response

    def _redirect_to_login(self, request):
        original_url = request.headers.get("x-forwarded-uri", "/")
        original_host = request.headers.get("x-forwarded-host", request.get_host())
        original_proto = request.headers.get("x-forwarded-proto", "https")
        # A WebSocket handshake arrives as ws/wss, and Django refuses to redirect
        # to either; the login and the way back are plain HTTP(S).
        original_proto = WEBSOCKET_TO_HTTP.get(original_proto, original_proto)

        if original_url.startswith("http"):
            next_url = original_url
        else:
            next_url = f"{original_proto}://{original_host}{original_url}"

        parsed = urlparse(next_url)
        if parsed.path == "/dashboard":
            next_url = urlunparse(parsed._replace(path="/dashboard/"))

        django_host = settings.FORWARD_AUTH_DJANGO_HOST
        query = urlencode({"next": next_url})
        login_url = f"{original_proto}://{django_host}{reverse('admin_login')}?{query}"
        return HttpResponseRedirect(login_url)
