"""Keys the owner must remove (permapress 0301): the chain read and the record."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.constants import OFF_KEY_EXPOSED
from permapress_api.auto_publish.constants import OFF_PREMIUM_ENDED
from permapress_api.auto_publish.crypto_utils import encrypt_private_key
from permapress_api.auto_publish.grants import GrantRefusedError
from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.grants import revoke_for_exposure
from permapress_api.auto_publish.key_removal import check_removal
from permapress_api.auto_publish.key_removal import key_is_active
from permapress_api.auto_publish.key_removal import open_removal
from permapress_api.auto_publish.key_removal import refresh_open
from permapress_api.auto_publish.key_removal import reopen_if_reinstalled
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.tests.conftest import MANAGED
from permapress_api.auto_publish.tests.conftest import SESSION_KEY
from permapress_api.auto_publish.tests.conftest import FakeRpc
from permapress_api.billing.models import Subscription
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.users.tests.factories import UserFactory

# --- the chain read -------------------------------------------------------------


def test_no_code_is_not_active(fake_rpc: FakeRpc) -> None:
    assert key_is_active(MANAGED, SESSION_KEY) is False
    assert [c["method"] for c in fake_rpc.calls] == ["eth_getCode"]


def test_active_signer(fake_rpc: FakeRpc) -> None:
    fake_rpc.install()
    assert key_is_active(MANAGED, SESSION_KEY) is True
    assert [c["method"] for c in fake_rpc.calls] == ["eth_getCode", "eth_call"]


def test_inactive_signer(fake_rpc: FakeRpc) -> None:
    fake_rpc.install(active=False)
    assert key_is_active(MANAGED, SESSION_KEY) is False


def test_rpc_error_raises(fake_rpc: FakeRpc) -> None:
    fake_rpc.fail = True
    with pytest.raises(ChainUnavailableError):
        key_is_active(MANAGED, SESSION_KEY)


# --- the record -----------------------------------------------------------------

WALLET = "0x00000000000000000000000000000000000000a1"
AUTH_UID = "0x" + "e" * 64


def _grant(**fields: object) -> PublishAutomationGrant:
    defaults: dict[str, object] = {
        "wallet_address": WALLET,
        "managed_address": MANAGED,
        "session_key_address": SESSION_KEY,
        "session_key_private_key_encrypted": encrypt_private_key("0x" + "4" * 64),
        "authorization_uid": AUTH_UID,
        "status": PublishAutomationGrant.Status.ACTIVE,
        "expires_at": timezone.now() + timedelta(days=30),
    }
    return PublishAutomationGrant.objects.create(**{**defaults, **fields})


def _pipeline() -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid="pub-seed-uid",
        wallet_address=WALLET,
        feed_url="https://saltline.example/rss",
        mapping_document={},
        enabled=True,
    )


@pytest.mark.django_db
def test_open_removal_copies_the_grant() -> None:
    grant = _grant()
    removal = open_removal(grant, opened_by="support-kim", reason="asked by owner")
    assert removal is not None
    assert removal.wallet_address == WALLET
    assert removal.chain_id == grant.chain_id
    assert removal.managed_address == MANAGED
    assert removal.session_key_address == SESSION_KEY
    assert removal.authorization_uid == AUTH_UID
    assert removal.expires_at == grant.expires_at
    assert removal.opened_by == "support-kim"
    assert removal.reason == "asked by owner"
    assert removal.closed_at is None
    assert not removal.closed_how


@pytest.mark.django_db
def test_open_removal_twice_is_one_row() -> None:
    grant = _grant()
    first = open_removal(grant, opened_by="incident")
    second = open_removal(grant, opened_by="support-kim")
    assert first is not None
    assert second is not None
    assert first.pk == second.pk
    assert SessionKeyRemoval.objects.count() == 1


@pytest.mark.django_db
def test_open_removal_without_key_is_none() -> None:
    assert open_removal(_grant(session_key_address=""), opened_by="incident") is None
    assert not SessionKeyRemoval.objects.exists()


@pytest.mark.django_db
def test_revoke_for_exposure_revokes_and_pauses() -> None:
    grant = _grant()
    pipeline = _pipeline()
    removal = revoke_for_exposure(grant, opened_by="incident")
    grant.refresh_from_db()
    pipeline.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED
    assert not pipeline.enabled
    assert removal is not None
    assert removal.closed_at is None


@pytest.mark.django_db
def test_revoke_for_exposure_says_why_it_turned_a_feed_off() -> None:
    # 0313: the support request's form pre-ticks the feeds the exposure turned off.
    was_on = _pipeline()
    was_off = _pipeline()
    was_off.enabled = False
    was_off.off_reason = OFF_PREMIUM_ENDED
    was_off.save()
    revoke_for_exposure(_grant(), opened_by="incident")
    was_on.refresh_from_db()
    was_off.refresh_from_db()
    assert was_on.off_reason == OFF_KEY_EXPOSED
    assert was_on.turned_off_at is not None
    assert was_off.off_reason == OFF_PREMIUM_ENDED
    assert was_off.turned_off_at is None


@pytest.mark.django_db
def test_reenrol_keeps_the_record() -> None:
    grant = _grant()
    revoke_for_exposure(grant, opened_by="incident")
    prepare_grant(wallet=WALLET, managed_address=MANAGED)
    grant.refresh_from_db()
    removal = SessionKeyRemoval.objects.get()
    assert grant.session_key_address != SESSION_KEY
    assert removal.session_key_address == SESSION_KEY
    assert removal.authorization_uid == AUTH_UID


# --- the admin action ------------------------------------------------------------

ACTION_URL = "/admin/auto_publish/publishautomationgrant/"


@pytest.mark.django_db
def test_admin_action_asks_first(client) -> None:
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    grant = _grant()
    res = client.post(
        ACTION_URL,
        {"action": "ask_owner_to_remove_key", "_selected_action": [grant.pk]},
    )
    assert res.status_code == status.HTTP_200_OK
    assert "Auto-publish stops" in res.content.decode()
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.ACTIVE
    assert not SessionKeyRemoval.objects.exists()


@pytest.mark.django_db
def test_admin_action_opens_and_revokes(client) -> None:
    staff = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(staff)
    grant = _grant()
    res = client.post(
        ACTION_URL,
        {
            "action": "ask_owner_to_remove_key",
            "_selected_action": [grant.pk],
            "post": "yes",
        },
    )
    assert res.status_code == status.HTTP_302_FOUND
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED
    removal = SessionKeyRemoval.objects.get()
    assert removal.opened_by == staff.username


def _staff_with(*codenames: str):
    user = UserFactory.create(is_staff=True)
    user.user_permissions.set(
        Permission.objects.filter(
            content_type__app_label="auto_publish",
            codename__in=codenames,
        ),
    )
    return user


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("codenames", "offered"),
    [
        (("view_publishautomationgrant",), False),
        (("view_publishautomationgrant", "change_publishautomationgrant"), True),
    ],
)
def test_admin_action_needs_change_permission(client, codenames, *, offered) -> None:
    client.force_login(_staff_with(*codenames))
    grant = _grant()
    page = client.get(ACTION_URL).content.decode()
    assert ('value="ask_owner_to_remove_key"' in page) is offered
    if offered:
        return
    client.post(
        ACTION_URL,
        {
            "action": "ask_owner_to_remove_key",
            "_selected_action": [grant.pk],
            "post": "yes",
        },
    )
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.ACTIVE
    assert not SessionKeyRemoval.objects.exists()


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("codenames", "offered"),
    [
        (("view_feeditemrun",), False),
        (("view_feeditemrun", "change_feeditemrun"), True),
    ],
)
def test_requeue_anchor_needs_change_permission(client, codenames, *, offered) -> None:
    client.force_login(_staff_with(*codenames))
    run = FeedItemRun.objects.create(
        pipeline=_pipeline(),
        item_key="ep1",
        status=FeedItemRun.Status.SEALED,
        anchor_status=FeedItemRun.AnchorStatus.GAVE_UP,
    )
    url = "/admin/auto_publish/feeditemrun/"
    page = client.get(url).content.decode()
    assert ('value="requeue_anchor"' in page) is offered
    client.post(url, {"action": "requeue_anchor", "_selected_action": [run.pk]})
    run.refresh_from_db()
    expected = (
        FeedItemRun.AnchorStatus.PENDING
        if offered
        else FeedItemRun.AnchorStatus.GAVE_UP
    )
    assert run.anchor_status == expected


@pytest.mark.django_db
def test_open_removal_reopens_a_closed_record() -> None:
    """A key closed `gone` before it was installed can be installed later (review)."""
    grant = _grant()
    first = open_removal(grant, opened_by="incident")
    assert first is not None
    first.closed_at = timezone.now()
    first.closed_how = SessionKeyRemoval.ClosedHow.GONE
    first.save()
    again = open_removal(grant, opened_by="support-kim")
    assert again is not None
    assert again.pk == first.pk
    assert again.closed_at is None
    assert not again.closed_how
    assert again.opened_by == "support-kim"


@pytest.mark.django_db
def test_reopening_a_removed_key_drops_the_revoked_uid() -> None:
    """
    The owner's removal revoked the record's uid, and Seed would revoke it again on the
    next removal and fail: the reopened record has none, so removal takes the key only.
    """
    grant = _grant()
    first = open_removal(grant, opened_by="incident")
    assert first is not None
    first.closed_at = timezone.now()
    first.closed_how = SessionKeyRemoval.ClosedHow.REMOVED
    first.save()
    again = open_removal(grant, opened_by="support-kim")
    assert again is not None
    assert again.closed_at is None
    assert not again.authorization_uid


@pytest.mark.django_db
def test_reopening_a_removed_key_keeps_a_newer_uid() -> None:
    grant = _grant()
    first = open_removal(grant, opened_by="incident")
    assert first is not None
    first.closed_at = timezone.now()
    first.closed_how = SessionKeyRemoval.ClosedHow.REMOVED
    first.authorization_uid = "0x" + "1" * 64
    first.save()
    again = open_removal(grant, opened_by="support-kim")
    assert again is not None
    assert again.authorization_uid == AUTH_UID


@pytest.mark.django_db
def test_reopening_a_gone_key_keeps_the_grants_uid() -> None:
    """Gone without the owner's button: nothing PermaPress saw revoked the uid."""
    grant = _grant()
    first = open_removal(grant, opened_by="incident")
    assert first is not None
    first.closed_at = timezone.now()
    first.closed_how = SessionKeyRemoval.ClosedHow.GONE
    first.save()
    again = open_removal(grant, opened_by="support-kim")
    assert again is not None
    assert again.authorization_uid == AUTH_UID


@pytest.mark.django_db
def test_a_stale_check_does_not_overwrite_a_close(fake_rpc: FakeRpc) -> None:
    """Two tabs: one closes the record `gone`; the other's check keeps that close."""
    removal = open_removal(_grant(), opened_by="incident")
    assert removal is not None
    stale = SessionKeyRemoval.objects.get(pk=removal.pk)
    assert refresh_open(WALLET) == []
    assert check_removal(stale) is True
    removal.refresh_from_db()
    assert removal.closed_how == SessionKeyRemoval.ClosedHow.GONE


# --- confirm after removal --------------------------------------------------------
# A tab that was mid-enrollment when support revoked the key must not set it active.

NEW_AUTH_UID = "0x" + "f" * 64


def _confirm() -> PublishAutomationGrant:
    return confirm_grant(
        wallet=WALLET,
        session_key_address=SESSION_KEY,
        authorization_uid=NEW_AUTH_UID,
    )


def _pending() -> PublishAutomationGrant:
    return _grant(
        status=PublishAutomationGrant.Status.PENDING_ENROLL,
        authorization_uid="",
    )


@pytest.mark.django_db
def test_confirm_refuses_a_revoked_grant() -> None:
    grant = _grant(status=PublishAutomationGrant.Status.REVOKED)
    with pytest.raises(GrantRefusedError):
        _confirm()
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED
    assert grant.authorization_uid == AUTH_UID


@pytest.mark.django_db
def test_confirm_refuses_a_key_revoked_for_exposure() -> None:
    grant = _grant()
    revoke_for_exposure(grant, opened_by="incident")
    with pytest.raises(GrantRefusedError):
        _confirm()
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.REVOKED


@pytest.mark.django_db
@pytest.mark.parametrize("closed", [False, True])
def test_confirm_refuses_a_key_with_a_record(*, closed: bool) -> None:
    """Whatever the grant's status, a key named in a record is never active again."""
    grant = _pending()
    removal = open_removal(grant, opened_by="incident")
    assert removal is not None
    if closed:
        removal.closed_at = timezone.now()
        removal.closed_how = SessionKeyRemoval.ClosedHow.REMOVED
        removal.save()
    with pytest.raises(GrantRefusedError):
        _confirm()
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.PENDING_ENROLL
    assert not grant.authorization_uid


@pytest.mark.django_db
def test_a_record_on_another_chain_does_not_refuse(settings) -> None:
    grant = _pending()
    SessionKeyRemoval.objects.create(
        wallet_address=WALLET,
        chain_id=settings.CHAIN_ID + 1,
        managed_address=MANAGED,
        session_key_address=SESSION_KEY,
        opened_by="incident",
    )
    _confirm()
    grant.refresh_from_db()
    assert grant.status == PublishAutomationGrant.Status.ACTIVE


@pytest.mark.django_db
def test_confirm_after_reenrol_takes_the_new_key() -> None:
    grant = _grant()
    revoke_for_exposure(grant, opened_by="incident")
    fresh = prepare_grant(wallet=WALLET, managed_address=MANAGED)
    confirmed = confirm_grant(
        wallet=WALLET,
        session_key_address=fresh.session_key_address,
        authorization_uid=NEW_AUTH_UID,
    )
    assert confirmed.status == PublishAutomationGrant.Status.ACTIVE


@pytest.mark.django_db
def test_confirm_view_answers_409() -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_key_removal_test",
        stripe_subscription_id="sub_key_removal_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    revoke_for_exposure(_grant(), opened_by="incident")
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        res = APIClient().post(
            "/api/auto-publish/automation/confirm",
            {"sessionKeyAddress": SESSION_KEY, "authorizationUid": NEW_AUTH_UID},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert "Turn on" in res.json()["error"]


# --- a closed record whose key a stale tab installed again ----------------------------


def _closed(grant: PublishAutomationGrant, how: str) -> SessionKeyRemoval:
    removal = open_removal(grant, opened_by="incident", reason="leaked in logs")
    assert removal is not None
    removal.closed_at = timezone.now()
    removal.closed_how = how
    removal.save()
    return removal


@pytest.mark.django_db
def test_refused_confirm_queues_a_recheck_of_a_closed_record(
    django_capture_on_commit_callbacks,
) -> None:
    removal = _closed(_pending(), SessionKeyRemoval.ClosedHow.REMOVED)
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.recheck_removed_key.apply_async",
        ) as queued,
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(GrantRefusedError),
    ):
        _confirm()
    queued.assert_called_once()
    assert queued.call_args.kwargs["args"] == [removal.pk]


@pytest.mark.django_db
def test_refused_confirm_of_an_open_record_queues_nothing(
    django_capture_on_commit_callbacks,
) -> None:
    revoke_for_exposure(_grant(), opened_by="incident")
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.recheck_removed_key.apply_async",
        ) as queued,
        django_capture_on_commit_callbacks(execute=True),
        pytest.raises(GrantRefusedError),
    ):
        _confirm()
    queued.assert_not_called()


@pytest.mark.django_db
def test_a_key_back_on_the_account_reopens_its_record(fake_rpc: FakeRpc) -> None:
    grant = _grant()
    revoke_for_exposure(grant, opened_by="incident", reason="leaked in logs")
    removal = SessionKeyRemoval.objects.get()
    removal.closed_at = timezone.now()
    removal.closed_how = SessionKeyRemoval.ClosedHow.REMOVED
    removal.save()
    fake_rpc.install()
    assert reopen_if_reinstalled(removal) is True
    removal.refresh_from_db()
    assert removal.closed_at is None
    assert not removal.closed_how
    # The uid on record was revoked when the owner removed the key; the tab's new one
    # comes from the client. Without one, removal only takes the key off the account.
    assert not removal.authorization_uid
    assert removal.expires_at == grant.expires_at
    assert removal.opened_by == "incident"
    assert removal.reason == "leaked in logs"
    shown = [(r.pk, checked) for r, checked in refresh_open(WALLET)]
    assert shown == [(removal.pk, True)]


@pytest.mark.django_db
def test_an_expired_record_reopens_with_the_grants_expiry(fake_rpc: FakeRpc) -> None:
    grant = _pending()
    removal = _closed(grant, SessionKeyRemoval.ClosedHow.EXPIRED)
    SessionKeyRemoval.objects.filter(pk=removal.pk).update(
        expires_at=timezone.now() - timedelta(days=1),
    )
    fake_rpc.install()
    assert reopen_if_reinstalled(removal) is True
    removal.refresh_from_db()
    assert removal.expires_at == grant.expires_at


@pytest.mark.django_db
def test_a_key_still_gone_leaves_the_record_closed(fake_rpc: FakeRpc) -> None:
    removal = _closed(_pending(), SessionKeyRemoval.ClosedHow.REMOVED)
    fake_rpc.install(active=False)
    assert reopen_if_reinstalled(removal) is False
    removal.refresh_from_db()
    assert removal.closed_how == SessionKeyRemoval.ClosedHow.REMOVED


@pytest.mark.django_db
def test_an_open_record_is_not_read(fake_rpc: FakeRpc) -> None:
    removal = open_removal(_pending(), opened_by="incident")
    assert removal is not None
    assert reopen_if_reinstalled(removal) is False
    assert fake_rpc.calls == []


@pytest.mark.django_db
def test_a_failed_read_raises_for_the_task_to_retry(fake_rpc: FakeRpc) -> None:
    removal = _closed(_pending(), SessionKeyRemoval.ClosedHow.REMOVED)
    fake_rpc.fail = True
    with pytest.raises(ChainUnavailableError):
        reopen_if_reinstalled(removal)
