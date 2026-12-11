from __future__ import annotations

from http import HTTPStatus
from urllib.parse import parse_qs
from urllib.parse import urlsplit

import pytest
from django.test import Client
from django.urls import reverse

from permapress_api.users.tests.factories import UserFactory


@pytest.mark.django_db
class TestAdminForwardAuth:
    def test_anonymous_redirects_to_admin_login(self):
        client = Client()
        url = reverse("ops_auth:forward-auth-admin")
        response = client.get(
            url,
            HTTP_X_FORWARDED_HOST="flower.local.permapress.xyz",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_URI="/",
        )
        assert response.status_code == HTTPStatus.FOUND
        assert "api.local.permapress.xyz" in response["Location"]
        assert "/admin/login/" in response["Location"]
        assert "next=" in response["Location"]
        assert "flower.local.permapress.xyz" in response["Location"]

    def test_next_keeps_every_query_parameter(self):
        staff = UserFactory(is_staff=True, password="pw-for-test")  # noqa: S106
        response = Client().get(
            reverse("ops_auth:forward-auth-admin"),
            HTTP_X_FORWARDED_HOST="flower.local.permapress.xyz",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_URI="/tasks?a=1&b=2",
        )
        login = urlsplit(response["Location"])
        (next_url,) = parse_qs(login.query)["next"]
        assert next_url == "https://flower.local.permapress.xyz/tasks?a=1&b=2"
        # And the login sends the user back to all of it.
        response = Client().post(
            f"{login.path}?{login.query}",
            {"username": staff.username, "password": "pw-for-test", "next": next_url},
        )
        assert response.status_code == HTTPStatus.FOUND
        assert response["Location"] == next_url

    @pytest.mark.parametrize(
        ("ws_proto", "http_proto"),
        [("wss", "https"), ("ws", "http")],
    )
    def test_websocket_request_redirects_over_http(self, ws_proto, http_proto):
        # Django refuses a redirect to ws:// or wss:// (PERMAPRESS-API-8).
        response = Client().get(
            reverse("ops_auth:forward-auth-admin"),
            HTTP_X_FORWARDED_HOST="fixtures.local.permapress.xyz",
            HTTP_X_FORWARDED_PROTO=ws_proto,
            HTTP_X_FORWARDED_URI="/websocket",
        )
        assert response.status_code == HTTPStatus.FOUND
        login = urlsplit(response["Location"])
        assert login.scheme == http_proto
        (next_url,) = parse_qs(login.query)["next"]
        assert next_url == f"{http_proto}://fixtures.local.permapress.xyz/websocket"

    def test_non_staff_redirects(self):
        user = UserFactory(is_staff=False)
        client = Client()
        client.force_login(user)
        url = reverse("ops_auth:forward-auth-admin")
        response = client.get(
            url,
            HTTP_X_FORWARDED_HOST="flower.local.permapress.xyz",
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_X_FORWARDED_URI="/",
        )
        assert response.status_code == HTTPStatus.FOUND

    def test_staff_ok_with_headers(self):
        user = UserFactory(is_staff=True, is_superuser=True)
        client = Client()
        client.force_login(user)
        url = reverse("ops_auth:forward-auth-admin")
        response = client.get(url)
        assert response.status_code == HTTPStatus.OK
        assert response["X-Forwarded-User"] == user.get_username()
        assert response["X-Forwarded-Is-Staff"] == "true"
        assert response["X-Forwarded-Admin"] == "true"
