from __future__ import annotations

from http import HTTPStatus
from typing import TYPE_CHECKING

import pytest
from django.contrib.admin.models import DELETION
from django.contrib.admin.models import LogEntry
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.urls import reverse

from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleChange
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import uid

if TYPE_CHECKING:
    from django.test import Client

pytestmark = pytest.mark.django_db


def _delete_url() -> str:
    return reverse("admin:handles_handle_delete", args=["kaxline"])


def _handle() -> Handle:
    row = Handle.objects.create(
        handle="kaxline",
        wallet_address=WALLET,
        seed_uid=uid(1),
        schema="identity",
    )
    HandleChange.objects.create(handle=row, from_seed_uid=uid(1), to_seed_uid=uid(2))
    return row


def test_superuser_deletes_a_handle_and_its_changes(admin_client: Client) -> None:
    _handle()
    response = admin_client.post(_delete_url(), {"post": "yes"})
    assert response.status_code == HTTPStatus.FOUND
    assert not Handle.objects.exists()
    assert not HandleChange.objects.exists()
    assert LogEntry.objects.filter(action_flag=DELETION, object_id="kaxline").exists()


def test_staff_without_superuser_cannot_delete(client: Client) -> None:
    _handle()
    staff = get_user_model().objects.create_user(
        username="staff",
        email="staff@example.com",
        password="test-password",  # noqa: S106
        is_staff=True,
    )
    staff.user_permissions.set(
        Permission.objects.filter(content_type__app_label="handles"),
    )
    client.force_login(staff)
    response = client.post(_delete_url(), {"post": "yes"})
    assert response.status_code == HTTPStatus.FORBIDDEN
    assert Handle.objects.filter(handle="kaxline").exists()
