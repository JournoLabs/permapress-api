"""Owner notifications (0221, 0223): preferences, support-changes email, the link."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import NotificationPreference
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.notifications import SUPPORT_CHANGES
from permapress_api.auto_publish.notifications import is_enabled
from permapress_api.auto_publish.notifications import preference_for
from permapress_api.auto_publish.notifications import send_support_changes
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.users.tests.factories import UserFactory

WALLET = "0x00000000000000000000000000000000000000a1"
ADDRESS = "editor@saltline.example"
CUSTOMER_EMAIL = "permapress_api.billing.services.customer_email"
SEND = "permapress_api.auto_publish.tasks.send_support_changes_email.apply_async"
# The owner endpoint reads the address through the views module's import.
VIEWS_CUSTOMER_EMAIL = "permapress_api.auto_publish.views.customer_email"
# secrets.token_urlsafe(32) is 43 characters.
MIN_TOKEN_LENGTH = 40
MAPPING = {
    "version": 1,
    "sourceKind": "rss",
    "mappings": [
        {"sourceId": "rss-title", "propertyName": "title"},
        {
            "propertyName": "slug",
            "resolve": "derive",
            "derive": {"from": "title", "fallback": True},
        },
        {"sourceId": "rss-content:encoded", "propertyName": "html"},
    ],
}


@pytest.fixture
def staff_id(db) -> int:
    return UserFactory.create(is_staff=True).pk


@pytest.fixture
def pipeline(db) -> FeedPipeline:
    return FeedPipeline.objects.create(
        publication_seed_uid="pub-uid",
        publication_name="Saltline Press",
        wallet_address=WALLET,
        feed_url="https://saltline.example/rss",
        mapping_document=MAPPING,
        enabled=False,
    )


def _change(
    pipeline: FeedPipeline,
    fields: list[str],
    staff_id: int,
    *,
    ago: timedelta = timedelta(0),
) -> FeedPipelineChange:
    return FeedPipelineChange.objects.create(
        pipeline=pipeline,
        actor=FeedPipelineChange.Actor.SUPPORT,
        staff_user_id=staff_id,
        fields=fields,
        created_at=timezone.now() - ago,
    )


def _html(message: object) -> str:
    assert isinstance(message, EmailMultiAlternatives)
    html = message.alternatives[0][0]
    assert isinstance(html, str)
    return html


# ---- scheduling ------------------------------------------------------------------


@pytest.mark.django_db
def test_a_support_write_schedules_the_email(
    pipeline: FeedPipeline,
    staff_id: int,
    django_capture_on_commit_callbacks,
) -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_1",
        stripe_subscription_id="sub_1",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    SupportAccess.objects.create(wallet_address=WALLET, enabled=True)
    token = sign_support_token(staff_user_id=staff_id, wallet=WALLET)
    with (
        mock.patch(SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        res = APIClient().put(
            f"/api/auto-publish/pipelines/{pipeline.pk}",
            {
                "feedUrl": "https://saltline.example/feed",
                "mappingDocument": MAPPING,
                "enabled": False,
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    assert res.status_code == status.HTTP_200_OK
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    send.assert_called_once_with(
        kwargs={"pipeline_id": pipeline.pk, "change_id": change.pk},
        countdown=15 * 60,
    )


# ---- sending ---------------------------------------------------------------------


@pytest.mark.django_db
def test_one_email_per_batch_after_the_last_change(
    pipeline: FeedPipeline,
    staff_id: int,
    settings,
) -> None:
    settings.SUPPORT_INBOX_EMAIL = "support@permapress.example"
    first = _change(pipeline, ["mapping_document"], staff_id, ago=timedelta(minutes=9))
    last = _change(pipeline, ["publish_when", "mapping_document"], staff_id)
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        # The first change's send finds a newer change and leaves it to that one.
        assert send_support_changes(pipeline.pk, first.pk) is False
        assert send_support_changes(pipeline.pk, last.pk) is True
        # Nothing left to send.
        assert send_support_changes(pipeline.pk, last.pk) is False

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.subject == "PermaPress support changed Saltline Press"
    assert message.to == [ADDRESS]
    assert message.reply_to == ["support@permapress.example"]
    token = NotificationPreference.objects.get(wallet_address=WALLET).unsubscribe_token
    url = f"https://api.permapress.xyz/notifications/off/{token}"
    assert message.extra_headers["List-Unsubscribe"] == f"<{url}>"
    assert (
        message.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    )
    assert "- The map\n- When\n" in message.body
    assert "It's off." in message.body
    assert url in message.body
    assert url in _html(message)
    assert not FeedPipelineChange.objects.filter(emailed_at__isnull=True).exists()


@pytest.mark.django_db
def test_no_reply_to_without_a_support_inbox(
    pipeline: FeedPipeline,
    staff_id: int,
    settings,
) -> None:
    settings.SUPPORT_INBOX_EMAIL = ""
    change = _change(pipeline, ["publish_when"], staff_id)
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        send_support_changes(pipeline.pk, change.pk)
    assert mail.outbox[0].reply_to == []


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("enabled", "sentence"),
    [
        (True, "Support turned it on. New items in the feed are published"),
        (False, "Support turned it off. Items that arrive while it's off"),
    ],
)
def test_turning_on_or_off_is_the_state_sentence(
    pipeline: FeedPipeline,
    staff_id: int,
    enabled: bool,  # noqa: FBT001
    sentence: str,
) -> None:
    pipeline.enabled = enabled
    pipeline.save()
    change = _change(pipeline, ["enabled"], staff_id)
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        send_support_changes(pipeline.pk, change.pk)
    body = mail.outbox[0].body
    assert sentence in body
    # Only the state changed, so there is no list.
    assert "What changed" not in body


@pytest.mark.django_db
def test_turned_off_preference_sends_nothing_and_settles_the_batch(
    pipeline: FeedPipeline,
    staff_id: int,
) -> None:
    preference = preference_for(WALLET, SUPPORT_CHANGES)
    preference.enabled = False
    preference.save()
    change = _change(pipeline, ["mapping_document"], staff_id)
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        assert send_support_changes(pipeline.pk, change.pk) is False
    assert mail.outbox == []
    change.refresh_from_db()
    assert change.emailed_at is not None


@pytest.mark.django_db
def test_no_address_sends_nothing_and_keeps_the_batch(
    pipeline: FeedPipeline,
    staff_id: int,
) -> None:
    change = _change(pipeline, ["mapping_document"], staff_id)
    with mock.patch(CUSTOMER_EMAIL, return_value=None):
        assert send_support_changes(pipeline.pk, change.pk) is False
    assert mail.outbox == []
    change.refresh_from_db()
    assert change.emailed_at is None


# ---- preferences -----------------------------------------------------------------


@pytest.mark.django_db
def test_default_is_on_and_the_row_gets_a_token() -> None:
    assert is_enabled(WALLET, SUPPORT_CHANGES) is True
    first = preference_for(WALLET, SUPPORT_CHANGES)
    again = preference_for(WALLET, SUPPORT_CHANGES)
    assert first.pk == again.pk
    assert len(first.unsubscribe_token) >= MIN_TOKEN_LENGTH


@pytest.mark.django_db
def test_owner_reads_and_changes_notifications() -> None:
    token = sign_billing_jwt(WALLET)
    client = APIClient()
    with mock.patch(VIEWS_CUSTOMER_EMAIL, return_value=ADDRESS):
        res = client.get("/api/notifications", HTTP_AUTHORIZATION=f"Bearer {token}")
        assert res.json() == {
            "address": ADDRESS,
            "preferences": {
                "supportChanges": True,
                "supportRequests": True,
                "republish": True,
                "feedLink": True,
            },
        }
        res = client.put(
            "/api/notifications",
            {"supportChanges": False},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {token}",
        )
    assert res.json()["preferences"] == {
        "supportChanges": False,
        "supportRequests": True,
        "republish": True,
        "feedLink": True,
    }
    assert is_enabled(WALLET, SUPPORT_CHANGES) is False


@pytest.mark.django_db
def test_notification_values_must_be_booleans() -> None:
    with mock.patch(VIEWS_CUSTOMER_EMAIL, return_value=ADDRESS):
        res = APIClient().put(
            "/api/notifications",
            {"supportChanges": "off"},
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}",
        )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_support_cannot_change_notifications(staff_id: int) -> None:
    SupportAccess.objects.create(wallet_address=WALLET, enabled=True)
    token = sign_support_token(staff_user_id=staff_id, wallet=WALLET)
    res = APIClient().get("/api/notifications", HTTP_AUTHORIZATION=f"Bearer {token}")
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


# ---- the unsubscribe page --------------------------------------------------------


@pytest.mark.django_db
def test_opening_the_link_changes_nothing(client) -> None:
    """Scanners and previews fetch every link: only the button turns it off (0223)."""
    token = preference_for(WALLET, SUPPORT_CHANGES).unsubscribe_token
    res = client.get(f"/notifications/off/{token}")
    assert res.status_code == status.HTTP_200_OK
    assert "Turn off Support changes emails?" in res.content.decode()
    assert is_enabled(WALLET, SUPPORT_CHANGES) is True


@pytest.mark.django_db
def test_turn_off_then_turn_back_on(client) -> None:
    token = preference_for(WALLET, SUPPORT_CHANGES).unsubscribe_token
    res = client.post(f"/notifications/off/{token}")
    assert "You won" in res.content.decode()
    assert "Turn back on" in res.content.decode()
    assert is_enabled(WALLET, SUPPORT_CHANGES) is False

    res = client.get(f"/notifications/off/{token}")
    assert "Turn back on" in res.content.decode()

    res = client.post(f"/notifications/on/{token}")
    assert "are on again" in res.content.decode()
    assert is_enabled(WALLET, SUPPORT_CHANGES) is True


@pytest.mark.django_db
def test_mail_clients_one_click_unsubscribe(client) -> None:
    token = preference_for(WALLET, SUPPORT_CHANGES).unsubscribe_token
    res = client.post(
        f"/notifications/off/{token}",
        "List-Unsubscribe=One-Click",
        content_type="application/x-www-form-urlencoded",
    )
    assert res.status_code == status.HTTP_200_OK
    assert is_enabled(WALLET, SUPPORT_CHANGES) is False


@pytest.mark.django_db
def test_an_unknown_link_is_not_found(client) -> None:
    res = client.get("/notifications/off/not-a-token")
    assert res.status_code == status.HTTP_404_NOT_FOUND
    assert "This link doesn" in res.content.decode()
    res = client.post("/notifications/on/not-a-token")
    assert res.status_code == status.HTTP_404_NOT_FOUND
