"""mark_grants_compromised: revoke grants whose key the rotated secret can't read."""

from __future__ import annotations

import json
from datetime import timedelta
from io import StringIO

import pytest
from django.core.management import call_command
from django.utils import timezone

from permapress_api.auto_publish.crypto_utils import encrypt_private_key
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval

pytestmark = pytest.mark.django_db

STOLEN = "0x00000000000000000000000000000000000000a1"
FRESH = "0x00000000000000000000000000000000000000b2"
KEY = "0x" + "4" * 64
OTHER_CHAIN = 10


def _grant(wallet: str, **fields: object) -> PublishAutomationGrant:
    defaults: dict[str, object] = {
        "wallet_address": wallet,
        "managed_address": "0x00000000000000000000000000000000000000cc",
        "session_key_address": "0x00000000000000000000000000000000000000dd",
        "session_key_private_key_encrypted": encrypt_private_key(KEY),
        "authorization_uid": "0x" + "e" * 64,
        "status": PublishAutomationGrant.Status.ACTIVE,
        "expires_at": timezone.now() + timedelta(days=30),
    }
    return PublishAutomationGrant.objects.create(**{**defaults, **fields})


def _pipeline(wallet: str) -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid="pub-seed-uid",
        wallet_address=wallet,
        feed_url="https://saltline.example/rss",
        mapping_document={},
        enabled=True,
    )


@pytest.fixture
def stolen_and_fresh(settings):
    """One grant stored under the old secret, one under the rotated one."""
    settings.AUTOMATION_KEY_SECRET = "old secret"  # noqa: S105
    stolen = _grant(STOLEN)
    settings.AUTOMATION_KEY_SECRET = "rotated secret"  # noqa: S105
    fresh = _grant(FRESH)
    return stolen, fresh


def _run(*args: str) -> list[dict]:
    out = StringIO()
    call_command("mark_grants_compromised", *args, stdout=out, stderr=StringIO())
    return [json.loads(line) for line in out.getvalue().splitlines()]


def test_revokes_only_grants_the_rotated_secret_cannot_read(stolen_and_fresh) -> None:
    stolen, fresh = stolen_and_fresh
    _pipeline(STOLEN)
    _pipeline(FRESH)

    rows = _run()

    assert [row["wallet"] for row in rows] == [STOLEN]
    assert rows[0]["sessionKeyAddress"] == stolen.session_key_address
    assert rows[0]["authorizationUid"] == stolen.authorization_uid
    assert rows[0]["statusBefore"] == "active"
    stolen.refresh_from_db()
    fresh.refresh_from_db()
    assert stolen.status == PublishAutomationGrant.Status.REVOKED
    assert fresh.status == PublishAutomationGrant.Status.ACTIVE
    assert not FeedPipeline.objects.get(wallet_address=STOLEN).enabled
    assert FeedPipeline.objects.get(wallet_address=FRESH).enabled


def test_keeps_the_on_chain_details_owners_need(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh

    _run()

    stolen.refresh_from_db()
    assert stolen.session_key_address == "0x00000000000000000000000000000000000000dd"
    assert stolen.authorization_uid == "0x" + "e" * 64


def test_dry_run_changes_nothing(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh
    _pipeline(STOLEN)

    rows = _run("--dry-run")

    assert [row["wallet"] for row in rows] == [STOLEN]
    stolen.refresh_from_db()
    assert stolen.status == PublishAutomationGrant.Status.ACTIVE
    assert FeedPipeline.objects.get(wallet_address=STOLEN).enabled


def test_lists_a_locally_revoked_grant_again(stolen_and_fresh) -> None:
    """A grant revoked only on the server may still be authorized on chain."""
    stolen, _ = stolen_and_fresh
    stolen.status = PublishAutomationGrant.Status.REVOKED
    stolen.save()

    rows = _run()

    assert rows[0]["statusBefore"] == "revoked"


# --- each unreadable key becomes a record the owner removes (0301) ------------------


def test_opens_a_record_per_unreadable_key(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh
    _run()
    removal = SessionKeyRemoval.objects.get()
    assert removal.wallet_address == STOLEN
    assert removal.session_key_address == stolen.session_key_address
    assert removal.opened_by == "incident"


def test_already_revoked_still_gets_a_record(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh
    stolen.status = PublishAutomationGrant.Status.REVOKED
    stolen.save()
    _run()
    assert SessionKeyRemoval.objects.filter(wallet_address=STOLEN).exists()


def test_pending_grant_gets_a_record(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh
    stolen.status = PublishAutomationGrant.Status.PENDING_ENROLL
    stolen.authorization_uid = ""
    stolen.save()
    _run()
    assert SessionKeyRemoval.objects.get().authorization_uid == ""


def test_dry_run_opens_nothing(stolen_and_fresh) -> None:
    _run("--dry-run")
    assert not SessionKeyRemoval.objects.exists()


def test_record_keeps_other_chain(stolen_and_fresh) -> None:
    stolen, _ = stolen_and_fresh
    stolen.chain_id = OTHER_CHAIN
    stolen.save()
    _run()
    assert SessionKeyRemoval.objects.get().chain_id == OTHER_CHAIN


# --- grants whose key the key signer holds (KMS) ---------------------------------

KMS = "0x00000000000000000000000000000000000000c3"


def test_leaves_kms_grants_alone(stolen_and_fresh) -> None:
    """A KMS key never decrypts here, by design: nothing on this box could leak it."""
    stolen, _ = stolen_and_fresh
    kms = _grant(
        KMS,
        session_key_address="0x00000000000000000000000000000000000000d4",
        session_key_private_key_encrypted="",
        key_id="1234abcd-12ab-34cd-56ef-1234567890ab",
    )
    _pipeline(KMS)

    rows = _run()

    assert [row["wallet"] for row in rows] == [STOLEN]
    kms.refresh_from_db()
    assert kms.status == PublishAutomationGrant.Status.ACTIVE
    assert FeedPipeline.objects.get(wallet_address=KMS).enabled
    assert not SessionKeyRemoval.objects.filter(
        session_key_address=kms.session_key_address,
    ).exists()
    stolen.refresh_from_db()
    assert stolen.status == PublishAutomationGrant.Status.REVOKED
