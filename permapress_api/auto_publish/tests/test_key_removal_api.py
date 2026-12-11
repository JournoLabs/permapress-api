"""The owner lists and checks keys to remove (permapress 0301)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.tests.conftest import MANAGED
from permapress_api.auto_publish.tests.conftest import SESSION_KEY
from permapress_api.auto_publish.tests.conftest import FakeRpc
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

WALLET = "0x00000000000000000000000000000000000000a1"
STRANGER = "0x00000000000000000000000000000000000000b2"
AUTH_UID = "0x" + "e" * 64
OTHER_CHAIN = 10
LIST = "/api/auto-publish/keys-to-remove"


def _check(pk: int) -> str:
    return f"{LIST}/{pk}/check"


def _removal(**fields: object) -> SessionKeyRemoval:
    defaults: dict[str, object] = {
        "wallet_address": WALLET,
        "managed_address": MANAGED,
        "session_key_address": SESSION_KEY,
        "authorization_uid": AUTH_UID,
        "expires_at": timezone.now() + timedelta(days=30),
        "opened_by": "incident",
    }
    return SessionKeyRemoval.objects.create(**{**defaults, **fields})


def _client(wallet: str = WALLET) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    return c


@pytest.fixture
def on(settings) -> None:
    settings.PERMAPRESS_ENV = "staging"


# --- the flag ---------------------------------------------------------------------


@pytest.mark.parametrize(("method", "path"), [("get", LIST), ("post", _check(1))])
def test_flag_off_is_404(settings, method: str, path: str) -> None:
    settings.PERMAPRESS_ENV = "production"
    _removal()
    assert getattr(_client(), method)(path).status_code == status.HTTP_404_NOT_FOUND


def test_capability_follows_the_flag(settings) -> None:
    settings.PERMAPRESS_ENV = "production"
    assert "keys-to-remove" not in APIClient().get("/health").json()["capabilities"]
    settings.PERMAPRESS_ENV = "staging"
    assert "keys-to-remove" in APIClient().get("/health").json()["capabilities"]


# --- who may ask ------------------------------------------------------------------


def test_needs_owner_token(on, settings) -> None:
    settings.SUPPORT_JWT_SECRET = "support secret"  # noqa: S105
    removal = _removal()
    assert APIClient().get(LIST).status_code == status.HTTP_401_UNAUTHORIZED
    staff = UserFactory.create(is_staff=True)
    support = APIClient()
    token = sign_support_token(staff_user_id=staff.pk, wallet=WALLET)
    support.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    assert support.get(LIST).status_code == status.HTTP_401_UNAUTHORIZED
    assert support.post(_check(removal.pk)).status_code == (
        status.HTTP_401_UNAUTHORIZED
    )


# --- the list ---------------------------------------------------------------------


def test_lists_open_keys(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    removal = _removal()
    assert _client().get(LIST).json() == {
        "keys": [
            {
                "id": removal.pk,
                "managedAddress": MANAGED,
                "sessionKeyAddress": SESSION_KEY,
                "authorizationUid": AUTH_UID,
                "expiresAt": removal.expires_at.isoformat(),
                "checked": True,
            },
        ],
    }


def test_blank_uid_is_null(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    _removal(authorization_uid="")
    assert _client().get(LIST).json()["keys"][0]["authorizationUid"] is None


def test_none_open_is_an_empty_list(on, fake_rpc: FakeRpc) -> None:
    _removal(wallet_address=STRANGER)
    assert _client().get(LIST).json() == {"keys": []}


def test_gone_key_closes_and_is_left_out(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install(active=False)
    removal = _removal()
    assert _client().get(LIST).json() == {"keys": []}
    removal.refresh_from_db()
    assert removal.closed_how == SessionKeyRemoval.ClosedHow.GONE
    assert removal.closed_at is not None


def test_expired_closes_without_a_read(on, fake_rpc: FakeRpc) -> None:
    removal = _removal(expires_at=timezone.now() - timedelta(minutes=1))
    assert _client().get(LIST).json() == {"keys": []}
    removal.refresh_from_db()
    assert removal.closed_how == SessionKeyRemoval.ClosedHow.EXPIRED
    assert fake_rpc.calls == []


def test_null_expiry_never_expires(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    _removal(expires_at=None)
    keys = _client().get(LIST).json()["keys"]
    assert len(keys) == 1
    assert keys[0]["expiresAt"] is None


def test_unreadable_chain_lists_unchecked(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.fail = True
    removal = _removal()
    keys = _client().get(LIST).json()["keys"]
    assert [(k["id"], k["checked"]) for k in keys] == [(removal.pk, False)]
    removal.refresh_from_db()
    assert removal.closed_at is None


def test_other_chain_not_listed(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    _removal(chain_id=OTHER_CHAIN)
    assert _client().get(LIST).json() == {"keys": []}
    assert fake_rpc.calls == []


# --- the check --------------------------------------------------------------------


def test_check_closes_removed(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install(active=False)
    removal = _removal()
    assert _client().post(_check(removal.pk)).json() == {"closed": True}
    removal.refresh_from_db()
    assert removal.closed_how == SessionKeyRemoval.ClosedHow.REMOVED


def test_check_still_active(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    removal = _removal()
    assert _client().post(_check(removal.pk)).json() == {"closed": False}
    removal.refresh_from_db()
    assert removal.closed_at is None


def test_check_503(on, fake_rpc: FakeRpc) -> None:
    fake_rpc.fail = True
    removal = _removal()
    res = _client().post(_check(removal.pk))
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    removal.refresh_from_db()
    assert removal.closed_at is None


def test_check_other_wallet_404(on, fake_rpc: FakeRpc) -> None:
    removal = _removal(wallet_address=STRANGER)
    assert _client().post(_check(removal.pk)).status_code == (status.HTTP_404_NOT_FOUND)


def test_check_closed_404(on, fake_rpc: FakeRpc) -> None:
    removal = _removal(
        closed_at=timezone.now(),
        closed_how=SessionKeyRemoval.ClosedHow.GONE,
    )
    assert _client().post(_check(removal.pk)).status_code == (status.HTTP_404_NOT_FOUND)
