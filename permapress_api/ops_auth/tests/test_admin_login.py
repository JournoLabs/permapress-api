from __future__ import annotations

from http import HTTPStatus

import pytest
from django.test import Client
from django.urls import reverse

from permapress_api.ops_auth.admin_login import AdminLoginView
from permapress_api.users.tests.factories import UserFactory


@pytest.mark.parametrize(
    "next_url",
    [
        "/admin/",
        "/admin/users/user/?q=1",
        "https://permapress.xyz/",
        "https://flower.local.permapress.xyz/tasks",
        "https://traefik.permapress.xyz:8443/dashboard/",
        "https://LOCAL.Flower.PermaPress.xyz/",
        "http://localhost:5555/",
        "https://localhost/",
        "http://flower.localhost/",
    ],
)
def test_allowed_next(next_url):
    assert AdminLoginView()._allowed_next(next_url)  # noqa: SLF001


@pytest.mark.parametrize(
    "next_url",
    [
        # Allowed domain only as a substring of a foreign URL
        "https://evil.example/?x=permapress.xyz",
        "https://evil.example/permapress.xyz",
        "https://evil.example/#localhost",
        "https://permapress.xyz.evil.example/",
        "https://localhost.evil.example/",
        "https://notpermapress.xyz/",
        "https://evilpermapress.xyz/",
        # Userinfo that looks like the allowed host
        "https://permapress.xyz@evil.example/",
        "https://permapress.xyz:pw@evil.example/",
        # Backslash and protocol-relative tricks
        "https://evil.example\\.permapress.xyz/",
        "//evil.example/",
        "/\\evil.example/",
        "///evil.example/",
        # Plain http off localhost
        "http://permapress.xyz/",
        "http://flower.local.permapress.xyz/",
        # Other schemes and junk
        "javascript:alert(1)//permapress.xyz",
        "httpx://permapress.xyz/",
        "ftp://permapress.xyz/",
        "permapress.xyz/admin/",
        "https://",
        "https://[::1/",
        # Login-loop guard
        "https://api.permapress.xyz/admin/login/",
        "https://api.permapress.xyz/admin/login/?next=/",
    ],
)
def test_rejected_next(next_url):
    assert not AdminLoginView()._allowed_next(next_url)  # noqa: SLF001


@pytest.mark.django_db
class TestAdminLoginRedirect:
    password = "correct-horse-battery-staple"  # noqa: S105

    def _login(self, next_url):
        user = UserFactory(is_staff=True, password=self.password)
        client = Client()
        return client.post(
            reverse("admin_login"),
            {
                "username": user.get_username(),
                "password": self.password,
                "next": next_url,
            },
        )

    def test_redirects_to_allowed_subdomain(self):
        response = self._login("https://flower.local.permapress.xyz/")
        assert response.status_code == HTTPStatus.FOUND
        assert response["Location"] == "https://flower.local.permapress.xyz/"

    @pytest.mark.parametrize(
        "next_url",
        [
            "https://evil.example/?x=permapress.xyz",
            "https://permapress.xyz.evil.example/",
        ],
    )
    def test_off_site_next_falls_back_to_admin(self, next_url):
        response = self._login(next_url)
        assert response.status_code == HTTPStatus.FOUND
        assert response["Location"] == reverse("admin:index")

    def test_password_sign_in_opens_admin_and_forward_auth(self):
        user = UserFactory.create(is_staff=True, password=self.password)
        client = Client()
        client.post(
            reverse("admin_login"),
            {"username": user.get_username(), "password": self.password},
        )
        assert client.get(reverse("admin:index")).status_code == HTTPStatus.OK
        response = client.get(reverse("ops_auth:forward-auth-admin"))
        assert response.status_code == HTTPStatus.OK
        assert response["X-Forwarded-User"] == user.get_username()
