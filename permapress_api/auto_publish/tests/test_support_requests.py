"""Support requests (0261): staff ask, the owner presses once, the server checks."""

from __future__ import annotations

import re
from datetime import timedelta
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.core import mail
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.constants import OFF_KEY_EXPOSED
from permapress_api.auto_publish.grants import revoke_for_exposure
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.models import SupportRequest
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.support_requests import REMOVE_OLD_KEY
from permapress_api.auto_publish.support_requests import RENEW_AUTOMATION
from permapress_api.auto_publish.support_requests import RETRY_FAILED
from permapress_api.auto_publish.support_requests import SUPPORT_ACCESS_ON
from permapress_api.auto_publish.support_requests import TITLES_SHOWN
from permapress_api.auto_publish.support_requests import TURN_FEEDS_ON
from permapress_api.auto_publish.support_requests import SupportRequestError
from permapress_api.auto_publish.support_requests import availability
from permapress_api.auto_publish.support_requests import create_request
from permapress_api.auto_publish.support_requests import send_support_request
from permapress_api.auto_publish.support_requests import status_label
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

WALLET = "0x00000000000000000000000000000000000000a1"
OTHER = "0x00000000000000000000000000000000000000b2"
OLD_EXECUTOR = "0x" + "1" * 40
NEW_EXECUTOR = "0x" + "2" * 40
ADDRESS = "editor@saltline.example"
CUSTOMER_EMAIL = "permapress_api.billing.services.customer_email"
SEND = "permapress_api.auto_publish.tasks.send_support_request_email.delay"


@pytest.fixture(autouse=True)
def _executor(settings) -> None:
    settings.SEED_EXECUTOR_ADDRESS = NEW_EXECUTOR


def _premium(wallet: str = WALLET) -> None:
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id=f"cus_{wallet[-4:]}",
        stripe_subscription_id=f"sub_{wallet[-4:]}",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )


def _grant(executor: str = OLD_EXECUTOR, **fields: object) -> PublishAutomationGrant:
    defaults: dict[str, object] = {
        "wallet_address": WALLET,
        "managed_address": "0x00000000000000000000000000000000000000cc",
        "session_key_address": "0x00000000000000000000000000000000000000dd",
        "session_key_private_key_encrypted": "x",
        "authorization_uid": "0x" + "e" * 64,
        "executor_address": executor,
        "status": PublishAutomationGrant.Status.ACTIVE,
        "expires_at": timezone.now() + timedelta(days=30),
    }
    return PublishAutomationGrant.objects.create(**{**defaults, **fields})


def _failed_runs(count: int) -> list[FeedItemRun]:
    pipeline = FeedPipeline.objects.create(
        publication_seed_uid="pub-uid",
        wallet_address=WALLET,
        feed_url="https://saltline.example/rss",
        mapping_document={"version": 1, "sourceKind": "rss", "mappings": []},
        enabled=True,
    )
    return [
        FeedItemRun.objects.create(
            pipeline=pipeline,
            item_key=f"item-{i}",
            item_title=f"Item {i}",
            status=FeedItemRun.Status.FAILED,
            error="Set up for an older Seed executor.",
        )
        for i in range(count)
    ]


def _ask(*actions: str, staff_id: int | None = None) -> SupportRequest:
    with mock.patch(SEND):
        return create_request(
            wallet=WALLET,
            actions=list(actions),
            reason="Owner asked by email on 30 Oct",
            staff_user_id=staff_id,
        )


def _owner(method: str, path: str, body: dict | None = None, wallet: str = WALLET):
    return getattr(APIClient(), method)(
        path,
        body,
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}",
    )


# ---- what staff may ask for -------------------------------------------------------


def test_a_grant_on_the_old_executor_needs_reconnecting() -> None:
    _premium()
    _grant()
    check = availability(WALLET)[RENEW_AUTOMATION]
    assert check.available
    assert not check.done
    assert OLD_EXECUTOR in check.fact


def test_a_grant_from_before_executors_were_recorded_needs_reconnecting() -> None:
    _premium()
    _grant(executor="")
    assert availability(WALLET)[RENEW_AUTOMATION].available


def test_a_current_grant_is_done_and_cant_be_asked_for() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    check = availability(WALLET)[RENEW_AUTOMATION]
    assert check.done
    assert not check.available
    with pytest.raises(SupportRequestError, match="Reconnect automation"):
        _ask(RENEW_AUTOMATION)


def test_an_owner_who_disconnected_isnt_asked_to_reconnect() -> None:
    _premium()
    _grant(status=PublishAutomationGrant.Status.REVOKED)
    assert not availability(WALLET)[RENEW_AUTOMATION].available


def test_without_the_executor_setting_reconnecting_cant_be_checked(settings) -> None:
    settings.SEED_EXECUTOR_ADDRESS = ""
    _premium()
    _grant()
    check = availability(WALLET)[RENEW_AUTOMATION]
    assert not check.available
    assert "MODULAR_ACCOUNT_MODULE_CONTRACT" in check.fact


def test_nothing_that_needs_premium_without_it() -> None:
    _grant()
    _failed_runs(1)
    checks = availability(WALLET)
    assert not checks[RENEW_AUTOMATION].available
    assert not checks[RETRY_FAILED].available


def test_retrying_needs_a_working_key_or_reconnecting_first() -> None:
    _premium()
    _grant()
    runs = _failed_runs(2)
    with pytest.raises(SupportRequestError, match="working key"):
        _ask(RETRY_FAILED)
    request = _ask(RETRY_FAILED, RENEW_AUTOMATION)
    # Registry order, whatever order staff ticked them in.
    assert request.actions == [RENEW_AUTOMATION, RETRY_FAILED]
    assert len(request.retry_run_ids) == len(runs)


def test_one_open_request_per_wallet() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    _ask(SUPPORT_ACCESS_ON)
    with pytest.raises(SupportRequestError, match="already has an open request"):
        _ask(SUPPORT_ACCESS_ON)


def test_a_reason_is_required() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    with mock.patch(SEND), pytest.raises(SupportRequestError, match="reason"):
        create_request(
            wallet=WALLET,
            actions=[SUPPORT_ACCESS_ON],
            reason="  ",
            staff_user_id=None,
        )


# ---- what the owner reads --------------------------------------------------------


def test_the_owner_reads_fixed_words_and_never_the_reason() -> None:
    _premium()
    _grant()
    runs = _failed_runs(TITLES_SHOWN + 1)
    request = _ask(RENEW_AUTOMATION, RETRY_FAILED)
    res = _owner("get", "/api/support-requests/current")
    assert res.status_code == status.HTTP_200_OK
    body = res.json()["request"]
    assert body["id"] == request.pk
    assert [a["key"] for a in body["actions"]] == [RENEW_AUTOMATION, RETRY_FAILED]
    renew, retry = body["actions"]
    assert renew["title"] == "Reconnect automation"
    assert renew["done"] is False
    assert retry["title"] == f"Try {len(runs)} failed items again"
    assert retry["verb"] == f"Try {len(runs)} items again"
    assert len(retry["titles"]) == TITLES_SHOWN
    assert retry["moreCount"] == 1
    assert len(retry["runs"]) == len(runs)
    assert "Owner asked" not in res.content.decode()


def test_one_failed_item_is_singular() -> None:
    _premium()
    _grant()
    _failed_runs(1)
    _ask(RENEW_AUTOMATION, RETRY_FAILED)
    retry = _owner("get", "/api/support-requests/current").json()["request"]["actions"][
        1
    ]
    assert retry["title"] == "Try 1 failed item again"


def test_another_wallet_sees_nothing() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    assert _owner("get", "/api/support-requests/current", wallet=OTHER).json() == {
        "request": None,
    }
    res = _owner("post", f"/api/support-requests/{request.pk}/seen", wallet=OTHER)
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_support_mode_never_sees_a_request() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=True)
    staff = UserFactory.create(is_staff=True)
    token = sign_support_token(staff_user_id=staff.pk, wallet=WALLET)
    res = APIClient().get(
        "/api/support-requests/current",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


def test_seen_is_recorded_once() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    first = _owner("post", f"/api/support-requests/{request.pk}/seen").json()["seenAt"]
    second = _owner("post", f"/api/support-requests/{request.pk}/seen").json()["seenAt"]
    assert first == second
    request.refresh_from_db()
    assert status_label(request).startswith("Seen")


# ---- the server decides done -----------------------------------------------------


def test_a_report_of_success_is_checked_not_believed() -> None:
    _premium()
    _grant()
    request = _ask(RENEW_AUTOMATION)
    res = _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": RENEW_AUTOMATION, "ok": True},
    )
    assert res.json() == {"done": False, "requestDone": False}
    PublishAutomationGrant.objects.filter(wallet_address=WALLET).update(
        executor_address=NEW_EXECUTOR,
    )
    res = _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": RENEW_AUTOMATION, "ok": True},
    )
    assert res.json() == {"done": True, "requestDone": True}
    request.refresh_from_db()
    assert request.done_at is not None
    assert _owner("get", "/api/support-requests/current").json() == {"request": None}


def test_a_failure_is_recorded_for_staff_and_cleared_when_done() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {
            "action": SUPPORT_ACCESS_ON,
            "ok": False,
            "error": "Couldn't reach the server.",
        },
    )
    request.refresh_from_db()
    assert status_label(request) == (
        "Failed: Turn on Support access: Couldn't reach the server."
    )
    SupportAccess.objects.filter(pk=WALLET).update(enabled=True)
    _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": SUPPORT_ACCESS_ON, "ok": True},
    )
    request.refresh_from_db()
    assert request.failed_action == ""
    assert status_label(request).startswith("Done")


def test_a_request_the_owner_settled_another_way_closes_on_read() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    SupportAccess.objects.filter(pk=WALLET).update(enabled=True)
    assert _owner("get", "/api/support-requests/current").json() == {"request": None}
    request.refresh_from_db()
    assert request.done_at is not None


def test_retried_items_count_as_done() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    runs = _failed_runs(2)
    request = _ask(RETRY_FAILED)
    FeedItemRun.objects.filter(pk__in=[r.pk for r in runs]).update(
        status=FeedItemRun.Status.AWAITING_SIGNER,
    )
    res = _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": RETRY_FAILED, "ok": True},
    )
    assert res.json()["done"] is True


def test_only_runs_try_again_can_take_are_named_or_hold_the_request() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    runs = _failed_runs(3)
    # Waiting for support to check what landed under its nonce key: no Try again.
    FeedItemRun.objects.filter(pk=runs[0].pk).update(needs_check=True)
    request = _ask(RETRY_FAILED)
    assert sorted(request.retry_run_ids) == sorted(r.pk for r in runs[1:])
    # The feed turned off since: Try again refuses these too, so the request is done.
    FeedPipeline.objects.filter(pk=runs[1].pipeline_id).update(enabled=False)
    res = _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": RETRY_FAILED, "ok": True},
    )
    assert res.json()["done"] is True


def test_nothing_to_retry_when_every_feed_is_off() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    runs = _failed_runs(1)
    FeedPipeline.objects.filter(pk=runs[0].pipeline_id).update(enabled=False)
    assert not availability(WALLET)[RETRY_FAILED].available


def test_report_names_an_action_in_the_request() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    res = _owner(
        "post",
        f"/api/support-requests/{request.pk}/report",
        {"action": RENEW_AUTOMATION, "ok": True},
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


# ---- the email ------------------------------------------------------------------


def test_opening_a_request_emails_the_owner_once(
    django_capture_on_commit_callbacks,
) -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    with (
        mock.patch(SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        request = create_request(
            wallet=WALLET,
            actions=[SUPPORT_ACCESS_ON],
            reason="Owner asked by email on 30 Oct",
            staff_user_id=None,
        )
    send.assert_called_once_with(request_id=request.pk)
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        assert send_support_request(request.pk) is True
        assert send_support_request(request.pk) is False
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.subject == "PermaPress support needs your OK"
    assert "Turn on Support access" in message.body
    assert "/support-request" in message.body
    assert "Owner asked" not in message.body
    assert (
        message.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    )


def test_the_email_respects_its_switch() -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    request = _ask(SUPPORT_ACCESS_ON)
    _owner("put", "/api/notifications", {"supportRequests": False})
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        assert send_support_request(request.pk) is False
    assert mail.outbox == []


# ---- the admin ------------------------------------------------------------------


def test_the_admin_form_shows_facts_and_disables_what_isnt_needed(client) -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    res = client.get(f"/admin/auto_publish/supportrequest/add/?wallet_address={WALLET}")
    assert res.status_code == status.HTTP_200_OK
    page = res.content.decode()
    assert "Active on the current executor" in page
    tags = {
        key: re.search(rf'<input[^>]*value="{key}"[^>]*>', page).group(0)
        for key in (RENEW_AUTOMATION, SUPPORT_ACCESS_ON)
    }
    assert "disabled" in tags[RENEW_AUTOMATION]
    assert "disabled" not in tags[SUPPORT_ACCESS_ON]


def test_the_admin_refuses_on_the_form_and_saves_once(client) -> None:
    _premium()
    SupportAccess.objects.create(wallet_address=WALLET, enabled=False)
    staff = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(staff)
    url = "/admin/auto_publish/supportrequest/add/"
    res = client.post(
        url,
        {"wallet_address": WALLET, "actions": [RENEW_AUTOMATION], "reason": "x"},
    )
    assert res.status_code == status.HTTP_200_OK
    assert "No key to reconnect" in res.content.decode()
    assert SupportRequest.objects.count() == 0
    with mock.patch(SEND):
        res = client.post(
            url,
            {
                "wallet_address": WALLET,
                "actions": [SUPPORT_ACCESS_ON],
                "reason": "Asked on 30 Oct",
            },
        )
    assert res.status_code == status.HTTP_302_FOUND
    request = SupportRequest.objects.get()
    assert request.staff_user == staff
    res = client.post(
        "/admin/auto_publish/supportrequest/",
        {"action": "withdraw_requests", "_selected_action": [request.pk]},
    )
    request.refresh_from_db()
    assert request.withdrawn_at is not None


def test_withdraw_needs_change_permission(client) -> None:
    staff = UserFactory.create(is_staff=True)
    staff.user_permissions.add(Permission.objects.get(codename="view_supportrequest"))
    client.force_login(staff)
    request = SupportRequest.objects.create(wallet_address=WALLET, reason="x")
    url = "/admin/auto_publish/supportrequest/"
    assert 'value="withdraw_requests"' not in client.get(url).content.decode()
    client.post(url, {"action": "withdraw_requests", "_selected_action": [request.pk]})
    request.refresh_from_db()
    assert request.withdrawn_at is None


# ---- after the server's key is exposed (0313) --------------------------------------


def _exposed(**fields: object) -> PublishAutomationGrant:
    """A grant revoke_for_exposure stopped: revoked, its key in a removal record."""
    grant = _grant(executor=NEW_EXECUTOR, **fields)
    revoke_for_exposure(grant, opened_by="incident")
    return grant


def _feed(name: str, *, enabled: bool = False, off_reason: str = "") -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid=f"pub-{name}",
        publication_name=name,
        wallet_address=WALLET,
        feed_url=f"https://{name.lower()}.example/rss",
        mapping_document={"version": 1, "sourceKind": "rss", "mappings": []},
        enabled=enabled,
        off_reason=off_reason,
    )


def _ask_feeds(*actions: str, feeds: list[FeedPipeline]) -> SupportRequest:
    with mock.patch(SEND):
        return create_request(
            wallet=WALLET,
            actions=list(actions),
            reason="Owner agreed by email",
            staff_user_id=None,
            turn_on_pipeline_ids=[feed.pk for feed in feeds],
        )


def test_a_key_the_server_revoked_can_be_reconnected() -> None:
    _premium()
    _exposed()
    check = availability(WALLET)[RENEW_AUTOMATION]
    assert check.available
    assert not check.done
    assert check.extra["exposed"] is True
    assert "stopped using it" in check.fact


def test_a_key_the_owner_disconnected_still_isnt_reconnected_for_them() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR, status=PublishAutomationGrant.Status.REVOKED)
    assert not availability(WALLET)[RENEW_AUTOMATION].available


def test_a_closed_record_still_marks_the_revoke_as_the_servers() -> None:
    _premium()
    grant = _exposed()
    SessionKeyRemoval.objects.filter(
        session_key_address=grant.session_key_address,
    ).update(
        closed_at=timezone.now(),
        closed_how=SessionKeyRemoval.ClosedHow.REMOVED,
    )
    assert availability(WALLET)[RENEW_AUTOMATION].available


def test_the_owner_reads_why_the_key_stopped_working() -> None:
    _premium()
    _exposed()
    _ask(RENEW_AUTOMATION)
    renew = _owner("get", "/api/support-requests/current").json()["request"]["actions"][
        0
    ]
    assert renew["sentence"].startswith("PermaPress replaced the keys it holds")
    assert "contract" not in renew["sentence"]


def test_removing_the_old_key_needs_an_open_record_and_the_flag(settings) -> None:
    _premium()
    settings.PERMAPRESS_ENV = "staging"
    assert not availability(WALLET)[REMOVE_OLD_KEY].available
    _exposed()
    check = availability(WALLET)[REMOVE_OLD_KEY]
    assert check.available
    assert "1 key" in check.fact
    settings.PERMAPRESS_ENV = "production"
    assert not availability(WALLET)[REMOVE_OLD_KEY].available


def test_a_record_past_its_expiry_isnt_a_key_to_remove(settings) -> None:
    _premium()
    settings.PERMAPRESS_ENV = "staging"
    _exposed(expires_at=timezone.now() + timedelta(days=1))
    SessionKeyRemoval.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
    assert not availability(WALLET)[REMOVE_OLD_KEY].available


def test_removing_the_old_key_is_done_when_no_record_is_open(settings) -> None:
    _premium()
    settings.PERMAPRESS_ENV = "staging"
    _exposed()
    request = _ask(REMOVE_OLD_KEY)
    SessionKeyRemoval.objects.update(
        closed_at=timezone.now(),
        closed_how=SessionKeyRemoval.ClosedHow.REMOVED,
    )
    assert _owner("get", "/api/support-requests/current").json()["request"] is None
    request.refresh_from_db()
    assert request.done_at is not None


def test_turning_feeds_on_lists_the_off_feeds_and_marks_the_exposed_ones() -> None:
    _premium()
    exposed = _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    other = _feed("Harbor")
    _feed("Running", enabled=True)
    check = availability(WALLET)[TURN_FEEDS_ON]
    assert check.available
    feeds = {feed.pk: flagged for feed, flagged in check.extra["feeds"]}
    assert feeds == {exposed.pk: True, other.pk: False}


def test_turning_feeds_on_needs_an_off_feed_and_premium() -> None:
    _feed("Running", enabled=True)
    assert not availability(WALLET)[TURN_FEEDS_ON].available
    _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    assert not availability(WALLET)[TURN_FEEDS_ON].available
    _premium()
    assert availability(WALLET)[TURN_FEEDS_ON].available


def test_turning_feeds_on_needs_picked_feeds_that_are_off_and_the_wallets() -> None:
    _premium()
    _exposed()
    _feed("Saltline")
    running = _feed("Running", enabled=True)
    theirs = FeedPipeline.objects.create(
        publication_seed_uid="pub-other",
        wallet_address=OTHER,
        feed_url="https://other.example/rss",
        mapping_document={},
    )
    with pytest.raises(SupportRequestError, match="Pick the feeds"):
        _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[])
    with pytest.raises(
        SupportRequestError,
        match="isn't one of this wallet's off feeds",
    ):
        _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[running])
    with pytest.raises(
        SupportRequestError,
        match="isn't one of this wallet's off feeds",
    ):
        _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[theirs])


def test_turning_feeds_on_needs_a_working_key_or_reconnecting_first() -> None:
    _premium()
    _exposed()
    feed = _feed("Saltline")
    with pytest.raises(SupportRequestError, match="needs a working key"):
        _ask_feeds(TURN_FEEDS_ON, feeds=[feed])
    request = _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[feed])
    assert request.turn_on_pipeline_ids == [feed.pk]


def test_the_owner_reads_the_feeds_by_name_and_what_wont_publish(settings) -> None:
    _premium()
    settings.PERMAPRESS_ENV = "staging"
    _exposed()
    one = _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    two = _feed("Harbor", off_reason=OFF_KEY_EXPOSED)
    _ask_feeds(REMOVE_OLD_KEY, TURN_FEEDS_ON, RENEW_AUTOMATION, feeds=[one, two])
    actions = _owner("get", "/api/support-requests/current").json()["request"][
        "actions"
    ]
    assert [a["key"] for a in actions] == [
        REMOVE_OLD_KEY,
        RENEW_AUTOMATION,
        TURN_FEEDS_ON,
    ]
    turn_on = actions[2]
    assert turn_on["title"] == "Turn 2 feeds back on"
    assert turn_on["verb"] == "Turn 2 feeds back on"
    assert "aren't published" in turn_on["sentence"]
    assert {f["pipelineId"] for f in turn_on["feeds"]} == {one.pk, two.pk}
    assert any(f["name"].startswith("Saltline") for f in turn_on["feeds"])


def test_one_feed_is_singular() -> None:
    _premium()
    _exposed()
    feed = _feed("Saltline")
    _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[feed])
    turn_on = _owner("get", "/api/support-requests/current").json()["request"][
        "actions"
    ][1]
    assert turn_on["title"] == "Turn 1 feed back on"


def test_turning_feeds_on_is_done_when_each_named_feed_is_on_or_deleted() -> None:
    _premium()
    _grant(executor=NEW_EXECUTOR)
    on_later = _feed("Saltline")
    deleted = _feed("Harbor")
    request = _ask_feeds(TURN_FEEDS_ON, feeds=[on_later, deleted])
    on_later.enabled = True
    on_later.save()
    actions = _owner("get", "/api/support-requests/current").json()["request"][
        "actions"
    ]
    assert actions[0]["done"] is False
    assert [f["pipelineId"] for f in actions[0]["feeds"]] == [deleted.pk]
    deleted.delete()
    assert _owner("get", "/api/support-requests/current").json()["request"] is None
    request.refresh_from_db()
    assert request.done_at is not None


def test_the_email_names_the_feeds_it_turns_on() -> None:
    _premium()
    _exposed()
    feed = _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    request = _ask_feeds(RENEW_AUTOMATION, TURN_FEEDS_ON, feeds=[feed])
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        assert send_support_request(request.pk) is True
    assert "Turn 1 feed back on: Saltline" in mail.outbox[0].body


def test_the_admin_form_lists_off_feeds_and_preticks_the_exposed_ones(client) -> None:
    _premium()
    _exposed()
    exposed = _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    other = _feed("Harbor")
    _feed("Running", enabled=True)
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    res = client.get(f"/admin/auto_publish/supportrequest/add/?wallet_address={WALLET}")
    page = res.content.decode()
    tags = {
        feed.pk: re.search(
            rf'<input[^>]*name="turn_on_feeds"[^>]*value="{feed.pk}"[^>]*>',
            page,
        ).group(0)
        for feed in (exposed, other)
    }
    assert "checked" in tags[exposed.pk]
    assert "checked" not in tags[other.pk]
    assert "Running" not in page
    assert "PermaPress replaced the keys it holds" in page


def test_the_admin_saves_the_picked_feeds(client) -> None:
    _premium()
    _exposed()
    feed = _feed("Saltline", off_reason=OFF_KEY_EXPOSED)
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    url = "/admin/auto_publish/supportrequest/add/"
    body = {
        "wallet_address": WALLET,
        "actions": [RENEW_AUTOMATION, TURN_FEEDS_ON],
        "reason": "Owner agreed by email",
    }
    res = client.post(url, body)
    assert res.status_code == status.HTTP_200_OK
    assert "Pick the feeds" in res.content.decode()
    with mock.patch(SEND):
        res = client.post(url, {**body, "turn_on_feeds": [feed.pk]})
    assert res.status_code == status.HTTP_302_FOUND
    assert SupportRequest.objects.get().turn_on_pipeline_ids == [feed.pk]
