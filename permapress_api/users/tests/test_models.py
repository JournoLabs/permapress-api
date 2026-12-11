from __future__ import annotations

from typing import TYPE_CHECKING

from django.urls import reverse

if TYPE_CHECKING:
    from permapress_api.users.models import User


def test_user_get_absolute_url(user: User):
    assert user.get_absolute_url() == reverse(
        "admin:users_user_change",
        args=[user.pk],
    )
