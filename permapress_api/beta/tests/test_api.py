from __future__ import annotations

from datetime import UTC
from datetime import datetime
from datetime import timedelta

import jwt
import pytest
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import RequestFactory
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.beta.admin import BetaInviteAdmin
from permapress_api.beta.jwt_utils import sign_beta_jwt
from permapress_api.beta.jwt_utils import verify_beta_jwt
from permapress_api.beta.models import BetaInvite
from permapress_api.beta.services import CODE_LENGTH
from permapress_api.beta.services import CROCKFORD_ALPHABET
from permapress_api.beta.services import create_invite
from permapress_api.beta.services import generate_plaintext_code
from permapress_api.beta.services import hash_code
from permapress_api.beta.services import maybe_send_invite_email
from permapress_api.beta.services import normalize_code
from permapress_api.beta.services import rotate_invite_code

UserModel = get_user_model()


@pytest.fixture
def api_client() -> APIClient:
    return APIClient()


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()


@pytest.mark.django_db
def test_redeem_and_status_roundtrip(api_client: APIClient) -> None:
    invite, plaintext = create_invite(label="test")
    redeem = api_client.post("/api/beta/redeem", {"code": plaintext}, format="json")
    assert redeem.status_code == status.HTTP_200_OK
    body = redeem.json()
    assert isinstance(body["token"], str)
    assert body["expiresAt"] is None
    assert verify_beta_jwt(body["token"]) == str(invite.id)

    invite.refresh_from_db()
    assert invite.redeemed_at is not None

    status_res = api_client.get(
        "/api/beta/status",
        HTTP_AUTHORIZATION=f"Bearer {body['token']}",
    )
    assert status_res.status_code == status.HTTP_200_OK
    assert status_res.json() == {"unlocked": True}

    second = api_client.post("/api/beta/redeem", {"code": plaintext}, format="json")
    assert second.status_code == status.HTTP_401_UNAUTHORIZED
    assert second.json()["error"] == "Invalid invite code"


@pytest.mark.django_db
def test_redeem_is_case_insensitive(api_client: APIClient) -> None:
    _, plaintext = create_invite()
    mixed = plaintext.upper()
    res = api_client.post(
        "/api/beta/redeem",
        {"code": f"  {mixed}  "},
        format="json",
    )
    assert res.status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_revoke_invalidates_status(api_client: APIClient) -> None:
    invite, plaintext = create_invite()
    redeem = api_client.post("/api/beta/redeem", {"code": plaintext}, format="json")
    token = redeem.json()["token"]

    invite.revoked_at = timezone.now()
    invite.save(update_fields=["revoked_at"])

    status_res = api_client.get(
        "/api/beta/status",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert status_res.status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_wrong_and_expired_codes(api_client: APIClient) -> None:
    wrong = api_client.post(
        "/api/beta/redeem",
        {"code": "not-a-real-code"},
        format="json",
    )
    assert wrong.status_code == status.HTTP_401_UNAUTHORIZED
    assert wrong.json()["error"] == "Invalid invite code"

    _, plaintext = create_invite(
        expires_at=timezone.now() - timedelta(hours=1),
    )
    expired = api_client.post("/api/beta/redeem", {"code": plaintext}, format="json")
    assert expired.status_code == status.HTTP_401_UNAUTHORIZED
    assert expired.json()["error"] == "Invalid invite code"


@pytest.mark.django_db
def test_missing_code_body(api_client: APIClient) -> None:
    res = api_client.post("/api/beta/redeem", {}, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert "error" in res.json()


@pytest.mark.django_db
def test_status_rejects_bad_tokens(api_client: APIClient, settings) -> None:
    missing = api_client.get("/api/beta/status")
    assert missing.status_code == status.HTTP_401_UNAUTHORIZED

    invite, _ = create_invite()
    no_typ = jwt.encode(
        {
            "jti": str(invite.id),
            "iat": datetime.now(tz=UTC),
        },
        settings.BETA_JWT_SECRET,
        algorithm="HS256",
    )
    bad_typ = api_client.get(
        "/api/beta/status",
        HTTP_AUTHORIZATION=f"Bearer {no_typ}",
    )
    assert bad_typ.status_code == status.HTTP_401_UNAUTHORIZED

    wrong_secret = jwt.encode(
        {
            "typ": "beta",
            "jti": str(invite.id),
            "iat": datetime.now(tz=UTC),
        },
        "wrong-secret-not-the-beta-secret!!",
        algorithm="HS256",
    )
    bad_sig = api_client.get(
        "/api/beta/status",
        HTTP_AUTHORIZATION=f"Bearer {wrong_secret}",
    )
    assert bad_sig.status_code == status.HTTP_401_UNAUTHORIZED


def test_hash_helpers_normalize_consistently() -> None:
    plaintext = "AbCdEfGh"
    assert normalize_code(f"  {plaintext}  ") == plaintext.lower()
    digest = hash_code(plaintext)
    assert digest != plaintext
    assert digest == hash_code(plaintext.upper())
    assert len(digest) == len(hash_code("x"))


def test_generate_plaintext_code_is_crockford_short() -> None:
    code = generate_plaintext_code()
    assert len(code) == CODE_LENGTH
    assert all(ch in CROCKFORD_ALPHABET for ch in code)


@pytest.mark.django_db
def test_create_invite_stores_plaintext_code() -> None:
    invite, plaintext = create_invite(label="stored")
    assert invite.code == normalize_code(plaintext)
    assert invite.code_hash == hash_code(plaintext)


@pytest.mark.django_db
def test_create_beta_invite_command(capsys: pytest.CaptureFixture[str]) -> None:
    call_command("create_beta_invite", "--email=a@b.co", "--label=Baserow #12")
    out = capsys.readouterr().out
    assert "Created invite" in out
    assert "code=" in out
    assert "emailed=a@b.co" in out
    line = next(line for line in out.splitlines() if line.startswith("code="))
    plaintext = line.removeprefix("code=")
    invite = BetaInvite.objects.get()
    assert invite.email == "a@b.co"
    assert invite.label == "Baserow #12"
    assert invite.code_hash == hash_code(plaintext)
    assert invite.code == normalize_code(plaintext)
    assert invite.code_hash != plaintext
    assert invite.emailed_at is not None
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["a@b.co"]
    assert plaintext.lower() in mail.outbox[0].body
    assert "?invite=" in mail.outbox[0].body


@pytest.mark.django_db
def test_create_invite_without_email_does_not_send() -> None:
    invite, plaintext = create_invite(label="no-mail")
    assert maybe_send_invite_email(invite, plaintext) is False
    assert len(mail.outbox) == 0
    assert invite.emailed_at is None


@pytest.mark.django_db
def test_maybe_send_invite_email_is_idempotent() -> None:
    invite, plaintext = create_invite(email="once@example.com")
    assert maybe_send_invite_email(invite, plaintext) is True
    assert maybe_send_invite_email(invite, plaintext) is False
    assert len(mail.outbox) == 1


@pytest.mark.django_db
def test_rotate_and_send_when_email_added() -> None:
    invite, old_code = create_invite(label="later")
    assert invite.email == ""
    invite.email = "later@example.com"
    invite.save(update_fields=["email"])
    new_code = rotate_invite_code(invite)
    assert new_code != old_code
    assert invite.code == normalize_code(new_code)
    assert hash_code(old_code) != invite.code_hash
    assert maybe_send_invite_email(invite, new_code) is True
    assert len(mail.outbox) == 1
    assert new_code.lower() in mail.outbox[0].body


@pytest.mark.django_db
def test_admin_create_with_email_sends(rf: RequestFactory) -> None:
    user = UserModel.objects.create_superuser(
        username="ops",
        email="ops@example.com",
        password="test-password",  # noqa: S106
    )
    admin = BetaInviteAdmin(BetaInvite, AdminSite())
    request = rf.post("/admin/beta/betainvite/add/")
    request.user = user

    request.session = {}
    request._messages = FallbackStorage(request)  # noqa: SLF001

    obj = BetaInvite(label="admin", email="guest@example.com")
    form = admin.get_form(request)(
        data={
            "label": "admin",
            "email": "guest@example.com",
            "expires_at": "",
        },
    )
    assert form.is_valid(), form.errors
    admin.save_model(request, obj, form, change=False)
    assert BetaInvite.objects.count() == 1
    saved = BetaInvite.objects.get()
    assert saved.emailed_at is not None
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["guest@example.com"]


@pytest.mark.django_db
def test_admin_blank_to_email_rotates_and_sends(rf: RequestFactory) -> None:
    user = UserModel.objects.create_superuser(
        username="ops2",
        email="ops2@example.com",
        password="test-password",  # noqa: S106
    )
    invite, old_code = create_invite(label="pending")
    old_hash = invite.code_hash

    admin = BetaInviteAdmin(BetaInvite, AdminSite())
    request = rf.post(f"/admin/beta/betainvite/{invite.pk}/change/")
    request.user = user

    request.session = {}
    request._messages = FallbackStorage(request)  # noqa: SLF001

    invite.email = "new@example.com"
    form = admin.get_form(request, obj=invite)(
        data={
            "label": "pending",
            "email": "new@example.com",
            "expires_at": "",
        },
        instance=invite,
    )
    assert form.is_valid(), form.errors
    admin.save_model(request, invite, form, change=True)
    invite.refresh_from_db()
    assert invite.email == "new@example.com"
    assert invite.code_hash != old_hash
    assert invite.emailed_at is not None
    assert len(mail.outbox) == 1
    assert hash_code(old_code) != invite.code_hash
    assert old_code.lower() not in mail.outbox[0].body


@pytest.mark.django_db
@override_settings(BETA_REDEEM_THROTTLE_RATE="2/minute")
def test_redeem_throttle_returns_429(api_client: APIClient) -> None:
    for _ in range(2):
        res = api_client.post(
            "/api/beta/redeem",
            {"code": "ZZZZZZZZ"},
            format="json",
        )
        assert res.status_code == status.HTTP_401_UNAUTHORIZED
    blocked = api_client.post(
        "/api/beta/redeem",
        {"code": "ZZZZZZZZ"},
        format="json",
    )
    assert blocked.status_code == status.HTTP_429_TOO_MANY_REQUESTS
    assert "Too many attempts" in str(blocked.data)


def test_jwt_sign_verify(settings) -> None:
    invite_id = "11111111-1111-1111-1111-111111111111"
    token = sign_beta_jwt(invite_id)
    assert verify_beta_jwt(token) == invite_id


@pytest.mark.django_db
@pytest.mark.parametrize("action", ["revoke_invites", "resend_invite_emails"])
def test_admin_actions_need_change_permission(client, action: str) -> None:
    staff = UserModel.objects.create_user(username="viewer", is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_betainvite"))
    client.force_login(staff)
    invite, _ = create_invite(label="view-only", email="reader@example.com")
    url = "/admin/beta/betainvite/"
    assert f'value="{action}"' not in client.get(url).content.decode()
    client.post(url, {"action": action, "_selected_action": [invite.pk]})
    after = BetaInvite.objects.get(pk=invite.pk)
    assert after.revoked_at is None
    assert after.code_hash == invite.code_hash
    assert not mail.outbox
