"""Premium ending turns every Auto-publish off, and says which (0222)."""

from __future__ import annotations

import importlib
from datetime import timedelta
from unittest import mock

import pytest
import stripe
from django.apps import apps
from django.core import mail
from django.core.mail import EmailMultiAlternatives
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.services import PREMIUM_ENDED_NAMED_MAX
from permapress_api.auto_publish.services import PREMIUM_ENDED_NAMED_WHEN_MORE
from permapress_api.auto_publish.services import feed_label
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.services import premium_ended_email_context
from permapress_api.auto_publish.services import turn_off_for_ended_subscription
from permapress_api.auto_publish.tasks import send_premium_ended_email
from permapress_api.billing.models import Subscription
from permapress_api.billing.services import handle_stripe_event

WALLET = "0x0000000000000000000000000000000000000001"
OTHER_WALLET = "0x0000000000000000000000000000000000000002"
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
SEND_DELAY = "permapress_api.auto_publish.tasks.send_premium_ended_email.delay"


def _subscription(wallet: str, sub_status: str) -> Subscription:
    return Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id=f"cus_{wallet[-4:]}",
        stripe_subscription_id=f"sub_{wallet[-4:]}",
        status=sub_status,
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )


def _pipeline(wallet: str = WALLET, **fields: object) -> FeedPipeline:
    defaults: dict[str, object] = {
        "publication_seed_uid": "pub-seed-uid",
        "wallet_address": wallet,
        "feed_url": "https://saltline.example/rss",
        "mapping_document": MAPPING,
        "enabled": True,
    }
    return FeedPipeline.objects.create(**{**defaults, **fields})


def _subscription_event(sub_status: str, event_type: str) -> dict:
    return {
        "id": "evt_ended",
        "type": event_type,
        "data": {
            "object": {
                "id": "sub_0001",
                "customer": "cus_0001",
                "status": sub_status,
                "cancel_at_period_end": False,
                "current_period_end": 1_800_000_000,
            },
        },
    }


def _handle(event: dict) -> None:
    # The webhook lists the customer's subscriptions; Stripe answers with the event's.
    current = stripe.Subscription.construct_from(event["data"]["object"], "sk_test")
    with (
        mock.patch(
            "permapress_api.billing.services.extract_wallet_from_customer",
            return_value=WALLET,
        ),
        mock.patch(
            "stripe.Subscription.list",
            return_value=mock.Mock(data=[current]),
        ),
    ):
        handle_stripe_event(event)  # type: ignore[arg-type]


# ---- the webhook ---------------------------------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("event_type", "sub_status"),
    [
        ("customer.subscription.deleted", "canceled"),
        ("customer.subscription.updated", "unpaid"),
        ("customer.subscription.updated", "incomplete_expired"),
    ],
)
def test_webhook_turns_off_feeds_when_subscription_ends(
    django_capture_on_commit_callbacks,
    event_type: str,
    sub_status: str,
) -> None:
    _subscription(WALLET, "active")
    on = _pipeline()
    already_off = _pipeline(enabled=False)
    other_chain = _pipeline(chain_id=current_chain_id() + 1)
    other_wallet = _pipeline(OTHER_WALLET)

    with (
        mock.patch(SEND_DELAY) as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _handle(_subscription_event(sub_status, event_type))

    on.refresh_from_db()
    assert on.enabled is False
    assert on.off_reason == "premium_ended"
    assert on.turned_off_at is not None
    already_off.refresh_from_db()
    assert already_off.off_reason == ""
    other_chain.refresh_from_db()
    assert other_chain.enabled is True
    other_wallet.refresh_from_db()
    assert other_wallet.enabled is True
    delay.assert_called_once_with(wallet=WALLET, pipeline_ids=[on.pk])


@pytest.mark.django_db
@pytest.mark.parametrize("sub_status", ["past_due", "active", "trialing"])
def test_webhook_leaves_feeds_on_until_the_subscription_ends(
    django_capture_on_commit_callbacks,
    sub_status: str,
) -> None:
    _subscription(WALLET, "active")
    on = _pipeline()

    with (
        mock.patch(SEND_DELAY) as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        _handle(_subscription_event(sub_status, "customer.subscription.updated"))

    on.refresh_from_db()
    assert on.enabled is True
    delay.assert_not_called()


@pytest.mark.django_db
def test_turn_off_counts_each_feed_once(django_capture_on_commit_callbacks) -> None:
    """A replayed webhook, or the poll after it, turns off nothing and sends nothing."""
    _subscription(WALLET, "canceled")
    _pipeline()

    with (
        mock.patch(SEND_DELAY) as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        first = turn_off_for_ended_subscription(WALLET)
        second = turn_off_for_ended_subscription(WALLET)

    assert len(first) == 1
    assert second == []
    assert delay.call_count == 1


# ---- the poll ------------------------------------------------------------------


@pytest.mark.django_db
def test_poll_turns_off_feeds_of_an_ended_subscription(
    django_capture_on_commit_callbacks,
) -> None:
    """In case the webhook was missed: the poll turns them off the same way."""
    _subscription(WALLET, "canceled")
    first = _pipeline()
    second = _pipeline(feed_url="https://harbour.example/feed")

    with (
        mock.patch(SEND_DELAY) as delay,
        mock.patch("permapress_api.auto_publish.services.fetch_feed_xml") as fetch,
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert poll_pipeline(first) == 0
        assert poll_pipeline(second) == 0

    fetch.assert_not_called()
    assert not FeedPipeline.objects.filter(enabled=True).exists()
    delay.assert_called_once_with(wallet=WALLET, pipeline_ids=[first.pk, second.pk])


@pytest.mark.django_db
def test_poll_skips_past_due_without_turning_off() -> None:
    """Stripe is still retrying the card: skip, as before, and catch up if it pays."""
    _subscription(WALLET, "past_due")
    pipeline = _pipeline()

    with mock.patch(SEND_DELAY) as delay:
        assert poll_pipeline(pipeline) == 0

    pipeline.refresh_from_db()
    assert pipeline.enabled is True
    assert pipeline.off_reason == ""
    assert pipeline.last_error == "Premium lapsed; polling skipped"
    delay.assert_not_called()


# ---- the email -----------------------------------------------------------------


def test_feed_label_names_publication_and_feed() -> None:
    named = FeedPipeline(
        publication_name="Saltline Press",
        feed_url="https://saltline.example/rss/",
    )
    unnamed = FeedPipeline(feed_url="https://harbour.example/feed?format=rss")
    assert feed_label(named) == "Saltline Press · saltline.example/rss"
    assert feed_label(unnamed) == "harbour.example/feed"


@pytest.mark.django_db
def test_email_names_every_feed_when_five_or_fewer() -> None:
    ids = [
        _pipeline(publication_name=f"Title {n}", enabled=False).pk
        for n in range(PREMIUM_ENDED_NAMED_MAX)
    ]
    context = premium_ended_email_context(ids)
    assert len(context["feeds"]) == PREMIUM_ENDED_NAMED_MAX
    assert context["more_count"] == 0
    assert context["count_phrase"] == "5 Auto-publish feeds"


@pytest.mark.django_db
def test_email_names_three_with_newest_runs_when_more_than_five() -> None:
    pipelines = [
        _pipeline(publication_name=f"Title {n}", enabled=False) for n in range(6)
    ]
    now = timezone.now()
    # Newest runs: Title 4, then Title 1, then Title 5. The rest have none.
    for pipeline, age in ((pipelines[4], 1), (pipelines[1], 2), (pipelines[5], 3)):
        FeedItemRun.objects.create(
            pipeline=pipeline,
            item_key=f"item-{pipeline.pk}",
            created_at=now - timedelta(days=age),
        )

    context = premium_ended_email_context([p.pk for p in pipelines])

    assert [f.split(" · ")[0] for f in context["feeds"]] == [
        "Title 4",
        "Title 1",
        "Title 5",
    ]
    assert context["more_count"] == len(pipelines) - PREMIUM_ENDED_NAMED_WHEN_MORE
    assert context["count_phrase"] == "6 Auto-publish feeds"


@pytest.mark.django_db
def test_email_count_phrase_is_singular_for_one_feed() -> None:
    context = premium_ended_email_context([_pipeline(enabled=False).pk])
    assert context["count_phrase"] == "1 Auto-publish feed"


def _html(message: object) -> str:
    assert isinstance(message, EmailMultiAlternatives)
    html = message.alternatives[0][0]
    assert isinstance(html, str)
    return html


@pytest.mark.django_db
def test_send_premium_ended_email(settings) -> None:
    settings.AUTH_DOMAIN = "https://app.permapress.xyz"
    ids = [
        _pipeline(publication_name="Salt & Pepper", enabled=False).pk,
        _pipeline(enabled=False, feed_url="https://harbour.example/feed").pk,
    ]
    with mock.patch(
        "permapress_api.auto_publish.tasks.customer_email",
        return_value="editor@saltline.example",
    ):
        assert send_premium_ended_email(wallet=WALLET, pipeline_ids=ids) is True

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.subject == "Your Auto-publish feeds are off"
    assert message.to == ["editor@saltline.example"]
    assert "turned\noff 2 Auto-publish feeds:" in message.body
    assert "- Salt & Pepper · saltline.example/rss" in message.body
    assert "- harbour.example/feed" in message.body
    assert "more" not in message.body
    assert "https://app.permapress.xyz/auto-publish" in message.body
    html = _html(message)
    assert "Salt &amp; Pepper · saltline.example/rss" in html
    assert "{%" not in html
    assert "{{" not in html


@pytest.mark.django_db
def test_send_premium_ended_email_says_and_n_more() -> None:
    ids = [_pipeline(enabled=False, publication_name=f"T{n}").pk for n in range(7)]
    with mock.patch(
        "permapress_api.auto_publish.tasks.customer_email",
        return_value="editor@saltline.example",
    ):
        send_premium_ended_email(wallet=WALLET, pipeline_ids=ids)

    message = mail.outbox[0]
    body = message.body
    assert body.count("\n- T") == PREMIUM_ENDED_NAMED_WHEN_MORE
    assert "- And 4 more" in body
    assert "And 4 more" in _html(message)


@pytest.mark.django_db
def test_send_premium_ended_email_without_an_address_sends_nothing() -> None:
    ids = [_pipeline(enabled=False).pk]
    with mock.patch(
        "permapress_api.auto_publish.tasks.customer_email",
        return_value=None,
    ):
        assert send_premium_ended_email(wallet=WALLET, pipeline_ids=ids) is False
    assert mail.outbox == []


# ---- publicationName and Turn on -----------------------------------------------


@pytest.fixture
def premium_wallet(db) -> str:
    _subscription(WALLET, "active")
    return WALLET


def _request(api_client: APIClient, method: str, path: str, body: dict):
    with (
        mock.patch(
            "permapress_api.billing.auth.verify_billing_jwt",
            return_value=WALLET,
        ),
        mock.patch(
            "permapress_api.auto_publish.views.feed_item_keys",
            return_value=[],
        ),
    ):
        return getattr(api_client, method)(
            path,
            body,
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )


@pytest.mark.django_db
def test_publication_name_is_stored_and_kept(premium_wallet: str) -> None:
    api_client = APIClient()
    body = {
        "publicationSeedUid": "pub-seed-uid",
        "feedUrl": "https://saltline.example/rss",
        "mappingDocument": MAPPING,
    }
    created = _request(
        api_client,
        "post",
        "/api/auto-publish/pipelines",
        {**body, "publicationName": "  Saltline Press  "},
    )
    assert created.status_code == status.HTTP_201_CREATED
    assert created.json()["publicationName"] == "Saltline Press"
    path = f"/api/auto-publish/pipelines/{created.json()['id']}"

    kept = _request(api_client, "put", path, body)
    assert kept.json()["publicationName"] == "Saltline Press"

    renamed = _request(api_client, "put", path, {**body, "publicationName": "Saltline"})
    assert renamed.json()["publicationName"] == "Saltline"

    refused = _request(api_client, "put", path, {**body, "publicationName": 7})
    assert refused.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_turn_on_clears_why_it_was_turned_off(premium_wallet: str) -> None:
    pipeline = _pipeline(
        enabled=False,
        off_reason="premium_ended",
        turned_off_at=timezone.now(),
    )
    res = _request(
        APIClient(),
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        {
            "feedUrl": pipeline.feed_url,
            "mappingDocument": MAPPING,
            "enabled": True,
        },
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["offReason"] is None
    assert res.json()["turnedOffAt"] is None
    assert res.json()["enabled"] is True


@pytest.mark.django_db
def test_pipeline_says_why_the_server_turned_it_off(premium_wallet: str) -> None:
    pipeline = _pipeline()
    with mock.patch(SEND_DELAY):
        turn_off_for_ended_subscription(WALLET)
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        res = APIClient().get(
            f"/api/auto-publish/pipelines/{pipeline.pk}",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.json()["offReason"] == "premium_ended"
    assert res.json()["turnedOffAt"] is not None


# ---- the migration -------------------------------------------------------------


@pytest.mark.django_db
def test_migration_turns_off_feeds_whose_premium_already_ended() -> None:
    migration = importlib.import_module(
        "permapress_api.auto_publish.migrations.0004_turn_off_ended_premium",
    )
    _subscription(WALLET, "canceled")
    _subscription(OTHER_WALLET, "past_due")
    ended = _pipeline()
    retrying = _pipeline(OTHER_WALLET)

    with mock.patch(SEND_DELAY) as delay:
        migration.turn_off_ended(apps, None)

    ended.refresh_from_db()
    assert ended.enabled is False
    assert ended.off_reason == "premium_ended"
    retrying.refresh_from_db()
    assert retrying.enabled is True
    delay.assert_not_called()


# ---- revoking needs no Premium -------------------------------------------------


@pytest.mark.django_db
def test_revoke_automation_without_premium() -> None:
    """A lapsed owner can still remove PermaPress's key (0219, 0222)."""
    _subscription(WALLET, "canceled")
    running = _pipeline()
    PublishAutomationGrant.objects.create(
        wallet_address=WALLET,
        managed_address="0x00000000000000000000000000000000000000aa",
        session_key_address="0x00000000000000000000000000000000000000bb",
        session_key_private_key_encrypted="x",
        authorization_uid="0x" + "c" * 64,
        status=PublishAutomationGrant.Status.ACTIVE,
    )
    with mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    ):
        res = APIClient().post(
            "/api/auto-publish/automation/revoke",
            {},
            format="json",
            HTTP_AUTHORIZATION="Bearer fake-token",
        )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["status"] == "revoked"
    running.refresh_from_db()
    assert running.enabled is False
