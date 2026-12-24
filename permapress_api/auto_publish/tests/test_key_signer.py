"""Grants whose session key the key signer holds in KMS (services/key-signer)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from django.conf import settings
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import key_signer
from permapress_api.auto_publish.crypto_utils import encrypt_private_key
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.grants import session_key_for_publish
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.publish_client import publish_property_bag
from permapress_api.auto_publish.views import PREPARE_SIGNER_ERROR
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

WALLET = "0x00000000000000000000000000000000000000a1"
MANAGED = "0x00000000000000000000000000000000000000cc"
KMS_ADDRESS = "0x00000000000000000000000000000000000000Bb"
KEY_ID = "1234abcd-12ab-34cd-56ef-1234567890ab"
SIGNER_URL = "https://abc123.lambda-url.eu-west-1.on.aws/"

SIGNER_SETTINGS = {
    "KEY_SIGNER_URL": SIGNER_URL,
    "KEY_SIGNER_REGION": "eu-west-1",
    "KEY_SIGNER_CREATE_ACCESS_KEY_ID": "AKIDEXAMPLE",
    "KEY_SIGNER_CREATE_SECRET_ACCESS_KEY": "wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",
}


class FakeSigner:
    """Answers the signer's routes; records each request with its headers."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: dict[str, httpx.Response] = {
            "/keys": httpx.Response(
                201,
                json={"keyId": KEY_ID, "address": KMS_ADDRESS},
            ),
            "/keys/disable": httpx.Response(204),
            "/keys/tag": httpx.Response(204),
        }

        self.refuse = False
        # Each /keys after the first gets a new key; see on_request for what Django
        # had stored when a request arrived.
        self.created = 0
        self.on_request: Any = None

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.on_request is not None:
            self.on_request(request)
        if self.refuse:
            msg = "refused"
            raise httpx.ConnectError(msg, request=request)
        if request.url.path == "/keys" and self.answers["/keys"].status_code == 201:  # noqa: PLR2004
            self.created += 1
            key_id = KEY_ID if self.created == 1 else f"{KEY_ID}-{self.created}"
            address = KMS_ADDRESS if self.created == 1 else f"0x{self.created:040x}"
            return httpx.Response(201, json={"keyId": key_id, "address": address})
        return self.answers[request.url.path]

    def bodies(self, path: str) -> list[dict[str, Any]]:
        return [json.loads(r.content) for r in self.requests if r.url.path == path]


@pytest.fixture
def signer():
    fake = FakeSigner()
    transport = httpx.MockTransport(fake.handler)
    real = httpx.Client
    with (
        override_settings(**SIGNER_SETTINGS),
        mock.patch(
            "permapress_api.auto_publish.key_signer.httpx.Client",
            side_effect=lambda **kw: real(transport=transport, **kw),
        ),
    ):
        yield fake


def test_sigv4_matches_aws_reference() -> None:
    """The same request signed by @smithy/signature-v4 (AWS's JS SDK signer)."""
    body = b'{"grantRef":"0xabc:11155420"}'
    headers = key_signer.sigv4_headers(
        url="https://abc123.lambda-url.eu-west-1.on.aws/keys",
        body=body,
        region="eu-west-1",
        access_key_id="AKIDEXAMPLE",
        secret_access_key="wJalrXUtnFEMI/K7MDENG+bPxRfiCYEXAMPLEKEY",  # noqa: S106
        now=datetime(2026, 12, 18, 10, 15, tzinfo=UTC),
    )
    assert headers["x-amz-date"] == "20261218T101500Z"
    assert headers["x-amz-content-sha256"] == (
        "293be9dfb061efef998ea9f6e1fe2fb91b7f7622f9b7427786cc85137c85e3da"
    )
    assert headers["authorization"] == (
        "AWS4-HMAC-SHA256 "
        "Credential=AKIDEXAMPLE/20261218/eu-west-1/lambda/aws4_request, "
        "SignedHeaders=content-type;host;x-amz-content-sha256;x-amz-date, "
        "Signature=3f76cb01276a69d2c0494b8dee58f98267f5545562068b9acd2351351f3e884b"
    )


def test_enabled_follows_the_url() -> None:
    with override_settings(KEY_SIGNER_URL=""):
        assert not key_signer.enabled()
    with override_settings(KEY_SIGNER_URL=SIGNER_URL):
        assert key_signer.enabled()


@pytest.mark.django_db
def test_prepare_stores_the_signers_key(signer: FakeSigner) -> None:
    grant = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    assert grant.key_id == KEY_ID
    assert grant.session_key_address == KMS_ADDRESS.lower()
    assert grant.session_key_private_key_encrypted == ""
    assert signer.bodies("/keys") == [
        {"grantRef": f"{WALLET}:{settings.CHAIN_ID}", "managedAddress": MANAGED},
    ]
    sent = signer.requests[0]
    assert sent.headers["authorization"].startswith(
        "AWS4-HMAC-SHA256 Credential=AKIDEXAMPLE/",
    )


@pytest.mark.django_db
def test_prepare_without_the_signer_makes_a_local_key() -> None:
    with override_settings(KEY_SIGNER_URL=""):
        grant = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    assert grant.key_id == ""
    assert grant.session_key_private_key_encrypted


@pytest.mark.django_db
def test_a_signer_error_changes_no_grant(signer: FakeSigner) -> None:
    with override_settings(KEY_SIGNER_URL=""):
        before = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    before.status = PublishAutomationGrant.Status.REVOKED
    before.save()
    signer.answers["/keys"] = httpx.Response(500, json={"error": "internal"})
    with pytest.raises(key_signer.KeySignerError):
        prepare_grant(wallet=WALLET, managed_address=MANAGED)
    after = PublishAutomationGrant.objects.get(pk=before.pk)
    assert after.session_key_address == before.session_key_address
    assert (
        after.session_key_private_key_encrypted
        == before.session_key_private_key_encrypted
    )
    assert after.key_id == ""
    assert after.status == PublishAutomationGrant.Status.REVOKED


@pytest.mark.django_db
def test_a_signer_error_creates_no_grant(signer: FakeSigner) -> None:
    signer.answers["/keys"] = httpx.Response(503)
    with pytest.raises(key_signer.KeySignerError):
        prepare_grant(wallet=WALLET, managed_address=MANAGED)
    assert not PublishAutomationGrant.objects.exists()


@pytest.mark.django_db
def test_an_unreachable_signer_is_a_signer_error(signer: FakeSigner) -> None:
    signer.refuse = True
    with pytest.raises(key_signer.KeySignerError):
        prepare_grant(wallet=WALLET, managed_address=MANAGED)
    assert not PublishAutomationGrant.objects.exists()


def _grant(**fields: object) -> PublishAutomationGrant:
    defaults: dict[str, object] = {
        "wallet_address": WALLET,
        "managed_address": MANAGED,
        "session_key_address": KMS_ADDRESS.lower(),
        "authorization_uid": "0x" + "e" * 64,
        "status": PublishAutomationGrant.Status.ACTIVE,
        "expires_at": timezone.now() + timedelta(days=30),
    }
    return PublishAutomationGrant.objects.create(**{**defaults, **fields})


@pytest.mark.django_db
def test_session_key_for_publish_names_the_kms_key() -> None:
    grant = _grant(key_id=KEY_ID)
    assert session_key_for_publish(grant) == {
        "sessionKey": {"keyId": KEY_ID, "address": KMS_ADDRESS.lower()},
    }


@pytest.mark.django_db
def test_session_key_for_publish_decrypts_a_local_key() -> None:
    key = "0x" + "4" * 64
    grant = _grant(session_key_private_key_encrypted=encrypt_private_key(key))
    assert session_key_for_publish(grant) == {"sessionKeyPrivateKey": key}


def test_publish_body_for_a_kms_grant_has_no_private_key() -> None:
    sent: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"seedUid": "0x" + "11" * 32})

    transport = httpx.MockTransport(handler)
    real = httpx.Client
    with mock.patch(
        "permapress_api.auto_publish.publish_client.httpx.Client",
        side_effect=lambda **kw: real(transport=transport, **kw),
    ):
        publish_property_bag(
            managed_address=MANAGED,
            session_key={"sessionKey": {"keyId": KEY_ID, "address": KMS_ADDRESS}},
            property_bag={"title": "T"},
            nonce_key="run:1:1",
            from_block=1,
        )
    assert sent[0]["sessionKey"] == {"keyId": KEY_ID, "address": KMS_ADDRESS}
    assert "sessionKeyPrivateKey" not in sent[0]


# --- a replaced or revoked grant's KMS key is disabled (Task 6) ---------------------

OLD_EXECUTOR = "0x0000000000000000000000000000000000000e01"
NEW_EXECUTOR = "0x0000000000000000000000000000000000000e02"


def _enrolled(executor: str) -> PublishAutomationGrant:
    from permapress_api.auto_publish.grants import confirm_grant  # noqa: PLC0415

    grant = prepare_grant(
        wallet=WALLET,
        managed_address=MANAGED,
        executor_address=executor,
    )
    return confirm_grant(
        wallet=WALLET,
        session_key_address=grant.session_key_address,
        authorization_uid="0x" + "cd" * 32,
    )


@pytest.mark.django_db
def test_rotating_a_kms_grant_disables_the_old_key_after_storing_the_new(
    signer: FakeSigner,
) -> None:
    old = _enrolled(OLD_EXECUTOR)
    stored_at_disable: list[str] = []

    def record(request: httpx.Request) -> None:
        if request.url.path == "/keys/disable":
            stored_at_disable.append(
                PublishAutomationGrant.objects.get(pk=old.pk).key_id,
            )

    signer.on_request = record
    rotated = prepare_grant(
        wallet=WALLET,
        managed_address=MANAGED,
        executor_address=NEW_EXECUTOR,
    )
    assert rotated.key_id != KEY_ID
    assert signer.bodies("/keys/disable") == [{"keyId": KEY_ID}]
    assert stored_at_disable == [rotated.key_id]


@pytest.mark.django_db
def test_rotating_keeps_the_new_key_when_disable_fails(signer: FakeSigner) -> None:
    _enrolled(OLD_EXECUTOR)
    signer.answers["/keys/disable"] = httpx.Response(500)
    rotated = prepare_grant(
        wallet=WALLET,
        managed_address=MANAGED,
        executor_address=NEW_EXECUTOR,
    )
    assert rotated.status == PublishAutomationGrant.Status.PENDING_ENROLL
    assert PublishAutomationGrant.objects.get(pk=rotated.pk).key_id == rotated.key_id


def _race_on_first_create(signer: FakeSigner, **kwargs: Any) -> list[Any]:
    """Run a second prepare while the first is waiting on the signer for its key."""
    inner: list[Any] = []

    def race(request: httpx.Request) -> None:
        if request.url.path == "/keys" and not inner:
            inner.append(None)
            inner[0] = prepare_grant(wallet=WALLET, managed_address=MANAGED, **kwargs)

    signer.on_request = race
    return inner


@pytest.mark.django_db
def test_concurrent_first_prepares_keep_one_key_and_disable_the_other(
    signer: FakeSigner,
) -> None:
    inner = _race_on_first_create(signer)
    outer = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    stored = PublishAutomationGrant.objects.get(wallet_address=WALLET)
    assert PublishAutomationGrant.objects.filter(wallet_address=WALLET).count() == 1
    assert outer.key_id == inner[0].key_id == stored.key_id == KEY_ID
    assert signer.bodies("/keys/disable") == [{"keyId": f"{KEY_ID}-2"}]


@pytest.mark.django_db
def test_concurrent_rotations_keep_one_key_and_disable_the_other(
    signer: FakeSigner,
) -> None:
    _enrolled(OLD_EXECUTOR)
    inner = _race_on_first_create(signer, executor_address=NEW_EXECUTOR)
    outer = prepare_grant(
        wallet=WALLET,
        managed_address=MANAGED,
        executor_address=NEW_EXECUTOR,
    )
    stored = PublishAutomationGrant.objects.get(wallet_address=WALLET)
    assert outer.key_id == inner[0].key_id == stored.key_id == f"{KEY_ID}-2"
    assert outer.session_key_address == stored.session_key_address
    # The enrolled key, replaced by the winner, and the loser's key: both off.
    assert sorted(b["keyId"] for b in signer.bodies("/keys/disable")) == [
        KEY_ID,
        f"{KEY_ID}-3",
    ]


@pytest.mark.django_db
def test_a_kept_grant_disables_nothing(signer: FakeSigner) -> None:
    _enrolled(OLD_EXECUTOR)
    prepare_grant(wallet=WALLET, managed_address=MANAGED, executor_address=OLD_EXECUTOR)
    assert signer.bodies("/keys/disable") == []


@pytest.mark.django_db
def test_rotating_a_local_grant_disables_nothing(signer: FakeSigner) -> None:
    with override_settings(KEY_SIGNER_URL=""):
        _enrolled(OLD_EXECUTOR)
    prepare_grant(wallet=WALLET, managed_address=MANAGED, executor_address=NEW_EXECUTOR)
    assert signer.bodies("/keys/disable") == []


@pytest.mark.django_db
def test_revoke_disables_a_kms_key(signer: FakeSigner) -> None:
    from permapress_api.auto_publish.grants import revoke_grant_local  # noqa: PLC0415

    _enrolled(OLD_EXECUTOR)
    revoked = revoke_grant_local(wallet=WALLET)
    assert revoked is not None
    assert revoked.status == PublishAutomationGrant.Status.REVOKED
    assert signer.bodies("/keys/disable") == [{"keyId": KEY_ID}]


@pytest.mark.django_db
def test_revoke_goes_ahead_when_the_signer_fails(signer: FakeSigner) -> None:
    from permapress_api.auto_publish.grants import revoke_grant_local  # noqa: PLC0415

    grant = _enrolled(OLD_EXECUTOR)
    signer.refuse = True
    with mock.patch("permapress_api.auto_publish.grants.logger") as log:
        revoke_grant_local(wallet=WALLET)
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED
    assert log.exception.called


@pytest.mark.django_db
def test_revoke_for_exposure_disables_a_kms_key(signer: FakeSigner) -> None:
    from permapress_api.auto_publish.grants import revoke_for_exposure  # noqa: PLC0415

    grant = _enrolled(OLD_EXECUTOR)
    signer.answers["/keys/disable"] = httpx.Response(503)
    with mock.patch("permapress_api.auto_publish.grants.logger") as log:
        revoke_for_exposure(grant, opened_by="test")
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED
    assert signer.bodies("/keys/disable") == [{"keyId": KEY_ID}]
    assert log.exception.called


# --- every key names its managed account (permapress 0319) -------------------------


def test_tag_key_sends_the_key_and_its_managed_address(signer: FakeSigner) -> None:
    key_signer.tag_key(KEY_ID, MANAGED)
    assert signer.bodies("/keys/tag") == [{"keyId": KEY_ID, "managedAddress": MANAGED}]


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (
            httpx.Response(404, json={"error": "not_found"}),
            key_signer.TagRouteMissingError,
        ),
        (
            httpx.Response(409, json={"error": "already_tagged"}),
            key_signer.AlreadyTaggedError,
        ),
        (
            httpx.Response(404, json={"error": "key_unavailable"}),
            key_signer.KeySignerError,
        ),
        (httpx.Response(500, json={"error": "internal"}), key_signer.KeySignerError),
    ],
)
def test_tag_key_names_each_refusal(
    signer: FakeSigner,
    answer: httpx.Response,
    error: type[Exception],
) -> None:
    signer.answers["/keys/tag"] = answer
    with pytest.raises(error) as raised:
        key_signer.tag_key(KEY_ID, MANAGED)
    assert type(raised.value) is error


def _tag_command() -> str:
    from io import StringIO  # noqa: PLC0415

    from django.core.management import call_command  # noqa: PLC0415

    out = StringIO()
    call_command("tag_signer_keys", stdout=out)
    return out.getvalue()


@pytest.mark.django_db
def test_tag_signer_keys_tags_every_open_signer_grant_on_this_chain(
    signer: FakeSigner,
) -> None:
    _grant(key_id=KEY_ID)
    _grant(
        wallet_address="0x00000000000000000000000000000000000000a2",
        managed_address="0x00000000000000000000000000000000000000c2",
        key_id="pending-key",
        status=PublishAutomationGrant.Status.PENDING_ENROLL,
    )
    # None of these is tagged: revoked, a local key, another chain's.
    _grant(
        wallet_address="0x00000000000000000000000000000000000000a3",
        key_id="revoked-key",
        status=PublishAutomationGrant.Status.REVOKED,
    )
    _grant(wallet_address="0x00000000000000000000000000000000000000a4", key_id="")
    _grant(
        wallet_address="0x00000000000000000000000000000000000000a5",
        key_id="other-chain-key",
        chain_id=settings.CHAIN_ID + 1,
    )
    assert "Tagged 2 signer keys; 0 not tagged." in _tag_command()
    assert signer.bodies("/keys/tag") == [
        {"keyId": KEY_ID, "managedAddress": MANAGED},
        {
            "keyId": "pending-key",
            "managedAddress": "0x00000000000000000000000000000000000000c2",
        },
    ]
    # A repeat is fine: the signer answers 204 for the same address.
    assert "Tagged 2 signer keys" in _tag_command()


@pytest.mark.django_db
def test_tag_signer_keys_logs_a_key_tagged_otherwise_and_goes_on(
    signer: FakeSigner,
) -> None:
    _grant(key_id=KEY_ID)
    _grant(
        wallet_address="0x00000000000000000000000000000000000000a2",
        key_id="second-key",
    )
    answers = iter(
        [httpx.Response(409, json={"error": "already_tagged"}), httpx.Response(204)],
    )

    def next_answer(request: httpx.Request) -> None:
        if request.url.path == "/keys/tag":
            signer.answers["/keys/tag"] = next(answers)

    signer.on_request = next_answer
    path = "permapress_api.auto_publish.management.commands.tag_signer_keys.logger"
    with mock.patch(path) as log:
        assert "Tagged 1 signer keys; 1 not tagged." in _tag_command()
    assert log.exception.called


@pytest.mark.django_db
def test_tag_signer_keys_skips_a_signer_without_the_route(signer: FakeSigner) -> None:
    _grant(key_id=KEY_ID)
    _grant(
        wallet_address="0x00000000000000000000000000000000000000a2",
        key_id="second-key",
    )
    signer.answers["/keys/tag"] = httpx.Response(404, json={"error": "not_found"})
    assert "no /keys/tag yet" in _tag_command()
    assert len(signer.bodies("/keys/tag")) == 1


@pytest.mark.django_db
def test_tag_signer_keys_never_fails_the_deploy(signer: FakeSigner) -> None:
    _grant(key_id=KEY_ID)
    signer.refuse = True
    assert "Tagged 0 signer keys; 1 not tagged." in _tag_command()


@pytest.mark.django_db
def test_tag_signer_keys_does_nothing_without_the_signer() -> None:
    _grant(key_id=KEY_ID)
    with override_settings(KEY_SIGNER_URL=""):
        assert "nothing to tag" in _tag_command()


# --- production refuses to start without the signer once it's required (Task 7) ----

PRODUCTION_ENV = {
    "DJANGO_SECRET_KEY": "x" * 50,
    "DJANGO_ADMIN_URL": "admin/",
    "MAILGUN_API_KEY": "key",
    "MAILGUN_DOMAIN": "mg.example.com",
    "REDIS_URL": "redis://redis:6379/0",
    "DATABASE_URL": "postgres://u:p@postgres:5432/db",
    "SENTRY_DSN": "",
}


def _load_production(
    code: str = "import config.settings.production",
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    """Import config.settings.production in a fresh interpreter with a clean env."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(Path(settings.BASE_DIR)),
        **PRODUCTION_ENV,
        **extra,
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=settings.BASE_DIR,
        check=False,
    )


def test_production_loads_without_the_signer_by_default() -> None:
    result = _load_production()
    assert result.returncode == 0, result.stderr


def test_production_refuses_a_required_signer_that_is_unset() -> None:
    result = _load_production(KEY_SIGNER_REQUIRED="true")
    assert result.returncode != 0
    assert "ImproperlyConfigured" in result.stderr
    assert "KEY_SIGNER_URL" in result.stderr


def test_production_loads_with_a_required_signer_that_is_set() -> None:
    result = _load_production(
        KEY_SIGNER_REQUIRED="true",
        KEY_SIGNER_URL=SIGNER_URL,
        KEY_SIGNER_REGION="eu-west-1",
        KEY_SIGNER_CREATE_ACCESS_KEY_ID="AKIDEXAMPLE",
        KEY_SIGNER_CREATE_SECRET_ACCESS_KEY="secret",  # noqa: S106
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, "production"),
        ({"PERMAPRESS_ENV": "staging"}, "staging"),
        ({"PERMAPRESS_ENV": "staging", "SENTRY_ENVIRONMENT": "drill"}, "drill"),
    ],
)
def test_sentry_files_errors_under_the_deploys_environment(
    extra: dict[str, str],
    expected: str,
) -> None:
    result = _load_production(
        "import config.settings.production, sentry_sdk;"
        "print(sentry_sdk.get_client().options['environment'])",
        **extra,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == expected


# --- Turn on while the signer is failing ---------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize("failure", ["unreachable", "refused"])
def test_prepare_answers_503_and_keeps_the_grant_when_the_signer_fails(
    signer: FakeSigner,
    failure: str,
) -> None:
    grant = PublishAutomationGrant.objects.create(
        wallet_address=WALLET,
        managed_address=MANAGED,
        session_key_address=KMS_ADDRESS.lower(),
        key_id=KEY_ID,
        status=PublishAutomationGrant.Status.REVOKED,
    )
    if failure == "unreachable":
        signer.refuse = True
    else:
        signer.answers["/keys"] = httpx.Response(403)
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_signer_test",
        stripe_subscription_id="sub_signer_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    res = APIClient().post(
        "/api/auto-publish/automation/prepare",
        {"managedAddress": MANAGED},
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}",
    )
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json() == {"error": PREPARE_SIGNER_ERROR}
    before = (grant.key_id, grant.session_key_address, grant.status, grant.updated_at)
    grant.refresh_from_db()
    assert before == (
        grant.key_id,
        grant.session_key_address,
        grant.status,
        grant.updated_at,
    )


# --- a disable that fails is retried, not only logged (final review) ---------------


@pytest.mark.django_db
def test_a_failed_disable_is_queued_to_retry(
    signer: FakeSigner,
    django_capture_on_commit_callbacks,
) -> None:
    from permapress_api.auto_publish.grants import revoke_grant_local  # noqa: PLC0415

    _enrolled(OLD_EXECUTOR)
    signer.answers["/keys/disable"] = httpx.Response(503)
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.disable_kms_key.apply_async",
        ) as queued,
        django_capture_on_commit_callbacks(execute=True),
    ):
        revoke_grant_local(wallet=WALLET)
    queued.assert_called_once()
    assert queued.call_args.kwargs["args"] == [KEY_ID]


@pytest.mark.django_db
def test_a_disable_that_works_queues_nothing(
    signer: FakeSigner,
    django_capture_on_commit_callbacks,
) -> None:
    from permapress_api.auto_publish.grants import revoke_grant_local  # noqa: PLC0415

    _enrolled(OLD_EXECUTOR)
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.disable_kms_key.apply_async",
        ) as queued,
        django_capture_on_commit_callbacks(execute=True),
    ):
        revoke_grant_local(wallet=WALLET)
    queued.assert_not_called()


def test_the_retry_task_disables_and_retries_on_signer_errors(
    signer: FakeSigner,
) -> None:
    from permapress_api.auto_publish.tasks import disable_kms_key  # noqa: PLC0415

    disable_kms_key.run(KEY_ID)
    assert signer.bodies("/keys/disable") == [{"keyId": KEY_ID}]
    assert key_signer.KeySignerError in disable_kms_key.autoretry_for
    signer.answers["/keys/disable"] = httpx.Response(500)
    with pytest.raises(key_signer.KeySignerError):
        disable_kms_key.run(KEY_ID)
