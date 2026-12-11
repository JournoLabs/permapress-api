from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.urls import reverse

from permapress_api.emails.registry import EMAIL_TEMPLATES
from permapress_api.emails.registry import get_template
from permapress_api.users.tests.factories import UserFactory

if TYPE_CHECKING:
    from django.test import Client

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff_client(client: Client) -> Client:
    user = UserFactory.create(is_staff=True)
    client.force_login(user)
    return client


@pytest.fixture
def user_client(client: Client) -> Client:
    user = UserFactory.create(is_staff=False)
    client.force_login(user)
    return client


def test_gallery_list_requires_staff(client: Client, user_client: Client) -> None:
    url = reverse("emails:gallery-list")
    assert client.get(url).status_code == HTTPStatus.FOUND
    assert user_client.get(url).status_code == HTTPStatus.FOUND


def test_gallery_list_ok_for_staff(staff_client: Client) -> None:
    response = staff_client.get(reverse("emails:gallery-list"))
    assert response.status_code == HTTPStatus.OK
    content = response.content.decode()
    assert "Private beta invite" in content
    assert "beta-invite" in content


def test_gallery_detail_renders_fixtures(staff_client: Client) -> None:
    response = staff_client.get(
        reverse("emails:gallery-detail", kwargs={"slug": "beta-invite"}),
    )
    assert response.status_code == HTTPStatus.OK
    content = response.content.decode()
    assert "AB12CD34" in content
    assert "app.permapress.xyz" in content


def test_gallery_detail_plaintext(staff_client: Client) -> None:
    response = staff_client.get(
        reverse("emails:gallery-detail", kwargs={"slug": "beta-invite"}),
        {"format": "text"},
    )
    assert response.status_code == HTTPStatus.OK
    content = response.content.decode()
    assert "Your invite code: AB12CD34" in content


def test_gallery_detail_html_only_template(staff_client: Client) -> None:
    """The component kit has no plaintext sibling; the detail view copes."""
    url = reverse("emails:gallery-detail", kwargs={"slug": "component-kit"})
    assert staff_client.get(url).status_code == HTTPStatus.OK
    # ?format=text must not 500 or render an empty <pre>; it falls back to HTML.
    response = staff_client.get(url, {"format": "text"})
    assert response.status_code == HTTPStatus.OK
    assert "Component kit" in response.content.decode()


def test_built_html_carries_imprint_tokens(staff_client: Client) -> None:
    """
    Guards the Maizzle build output: if `just emails-build` was skipped or the
    @theme block drifted from ../permapress tokens, the inlined hexes go stale.
    """
    response = staff_client.get(
        reverse("emails:gallery-detail", kwargs={"slug": "beta-invite"}),
    )
    content = response.content.decode().lower()
    assert "#c026d3" in content  # --press on the primary button
    assert "#f7f9f9" in content  # --wash page ground


def test_gallery_detail_unknown_slug(staff_client: Client) -> None:
    response = staff_client.get(
        reverse("emails:gallery-detail", kwargs={"slug": "no-such-template"}),
    )
    assert response.status_code == HTTPStatus.NOT_FOUND


def test_registry_beta_invite() -> None:
    spec = get_template("beta-invite")
    assert spec is not None
    assert spec.html_template == "emails/beta-invite.html"
    assert len(EMAIL_TEMPLATES) >= 1
