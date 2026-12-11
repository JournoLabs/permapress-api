"""Public HTML site and allauth account pages are not mounted."""

from http import HTTPStatus

import pytest
from django.urls import reverse


@pytest.mark.django_db
def test_root_redirects_to_admin(client):
    response = client.get("/")
    assert response.status_code == HTTPStatus.FOUND
    assert response["Location"] == reverse("admin:index")


@pytest.mark.django_db
def test_accounts_login_not_mounted(client):
    response = client.get("/accounts/login/")
    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
def test_about_not_mounted(client):
    response = client.get("/about/")
    assert response.status_code == HTTPStatus.NOT_FOUND


@pytest.mark.django_db
def test_admin_login_is_available(client):
    response = client.get(reverse("admin_login"))
    assert response.status_code == HTTPStatus.OK
