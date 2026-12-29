from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from django.core.cache import cache

from permapress_api.users.tests.factories import UserFactory

if TYPE_CHECKING:
    from permapress_api.users.models import User


@pytest.fixture(autouse=True)
def _empty_cache() -> None:
    """Limits count in the cache, and one test's requests must not reach the next."""
    cache.clear()


@pytest.fixture(autouse=True)
def _media_storage(settings, tmpdir) -> None:
    settings.MEDIA_ROOT = tmpdir.strpath


@pytest.fixture
def user(db) -> User:
    return UserFactory.create()
