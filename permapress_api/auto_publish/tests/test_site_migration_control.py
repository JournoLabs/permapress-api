"""Pause, resume, cancel, progress and the Re-publish emails."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.template.loader import render_to_string
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.models import NotificationPreference
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.services import premium_ended_email_context
from permapress_api.auto_publish.services import turn_off_for_ended_subscription
from permapress_api.auto_publish.site_migration import control
from permapress_api.auto_publish.site_migration import ticker
from permapress_api.auto_publish.site_migration.views import migration_to_dict
from permapress_api.auto_publish.tasks import send_premium_ended_email
from permapress_api.auto_publish.tasks import send_republish_email
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.emails.registry import EMAIL_TEMPLATES

pytestmark = pytest.mark.django_db

Status = FeedItemRun.Status
State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
ADDRESS = "author@example.com"
CUSTOMER_EMAIL = "permapress_api.billing.services.customer_email"
TASKS_CUSTOMER_EMAIL = "permapress_api.auto_publish.tasks.customer_email"
REPUBLISH_SEND = "permapress_api.auto_publish.tasks.send_republish_email.delay"
PREMIUM_SEND = "permapress_api.auto_publish.tasks.send_premium_ended_email.delay"
MAP = "permapress_api.auto_publish.tasks.map_feed_item.delay"


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"
    settings.AUTH_DOMAIN = "https://app.permapress.test"
    settings.API_PUBLIC_URL = "https://api.permapress.test"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


@pytest.fixture(autouse=True)
def mapped():
    with mock.patch(MAP):
        yield


@pytest.fixture
def premium(db):
    return Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )


@pytest.fixture
def api(premium) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(MIGRATION_WALLET)}")
    return c


def cand(m, slug) -> MigrationCandidate:
    return m.candidates.get(canonical_url=f"https://ghost.test/{slug}")


def approve(m, *slugs) -> MigrationApproval:
    cands = [cand(m, s) for s in slugs]
    a = MigrationApproval.objects.create(
        migration=m,
        list_hash=str(m.pk).ljust(64, "0"),
        candidate_ids=[c.pk for c in cands],
        message="signed",
        signer=m.wallet_address,
        issued_at=timezone.now(),
    )
    MigrationCandidate.objects.filter(pk__in=[c.pk for c in cands]).update(
        state=State.APPROVED,
        approval=a,
    )
    Migration.objects.filter(pk=m.pk).update(
        status=Migration.Status.RUNNING,
        approved_count=len(cands),
        approved_at=timezone.now(),
    )
    m.refresh_from_db()
    return a


@pytest.fixture
def running(ready_migration, premium, grant):
    approve(ready_migration, "post-1", "post-2", "post-3")
    return ready_migration


def post(api, m, action):
    return api.post(f"/api/migrations/{m.pk}/{action}")


# --- pause, resume, cancel ---------------------------------------------------------


def test_pause_lets_the_publishing_post_finish_and_starts_nothing_new(api, running):
    first = ticker.tick()
    FeedItemRun.objects.filter(pk=first).update(status=Status.PUBLISHING)
    res = post(api, running, "pause")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["status"] == "paused"
    assert res.data["pausedReason"] == "author"
    assert res.data["pausedAt"] is not None
    assert FeedItemRun.objects.get(pk=first).status == Status.PUBLISHING
    FeedItemRun.objects.filter(pk=first).update(status=Status.SEALED)
    assert ticker.tick() is None
    assert cand(running, "post-2").state == State.APPROVED
    assert post(api, running, "pause").status_code == status.HTTP_409_CONFLICT


def test_resume_starts_it_again(api, running):
    post(api, running, "pause")
    res = post(api, running, "resume")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["status"] == "running"
    assert res.data["pausedReason"] is None
    assert res.data["pausedAt"] is None
    assert post(api, running, "resume").data["code"] == "not_paused"


def test_resume_after_a_map_change_needs_a_new_test(api, running):
    control.pause(running, Migration.PausedReason.MAP_CHANGED)
    running.pipeline.mapping_updated_at = timezone.now()
    running.pipeline.save()
    res = post(api, running, "resume")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "needs_test"
    FeedItemRun.objects.create(
        pipeline=running.pipeline,
        migration=running,
        item_key=f"__test__:{running.pk}",
        status=Status.TESTED,
    )
    assert post(api, running, "resume").status_code == status.HTTP_200_OK


def test_resume_after_an_author_pause_still_needs_a_test_if_the_map_changed(
    api,
    running,
):
    control.pause(running, Migration.PausedReason.AUTHOR)
    running.pipeline.mapping_updated_at = timezone.now() + timedelta(seconds=1)
    running.pipeline.save()
    assert post(api, running, "resume").data["code"] == "needs_test"


def test_resume_after_grant_inactive_needs_an_active_grant(api, running):
    control.pause(running, Migration.PausedReason.GRANT_INACTIVE)
    PublishAutomationGrant.objects.update(status=PublishAutomationGrant.Status.REVOKED)
    res = post(api, running, "resume")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "grant_inactive"
    PublishAutomationGrant.objects.all().delete()
    make_grant(MIGRATION_WALLET)
    assert post(api, running, "resume").status_code == status.HTTP_200_OK


def test_cancel_works_without_premium_and_frees_the_scope(api, running):
    Subscription.objects.update(status="canceled")
    assert post(api, running, "pause").status_code == status.HTTP_403_FORBIDDEN
    res = post(api, running, "cancel")
    assert res.status_code == status.HTTP_200_OK
    assert res.data["status"] == "cancelled"
    assert res.data["cancelledAt"] is not None
    assert ticker.tick() is None
    assert post(api, running, "cancel").status_code == status.HTTP_409_CONFLICT
    Subscription.objects.update(status="active")
    with mock.patch(
        "permapress_api.auto_publish.site_migration.views.check_target",
        side_effect=lambda _w, uid: mock.Mock(schema="publication", seed_uid=uid),
    ):
        again = api.post(
            "/api/migrations",
            {"publicationSeedUid": MIGRATION_PUBLICATION, "sourceUrl": "ghost.test"},
            format="json",
        )
    assert again.status_code == status.HTTP_201_CREATED


def test_cancel_refused_once_done(api, running):
    Migration.objects.filter(pk=running.pk).update(status=Migration.Status.DONE)
    res = post(api, running, "cancel")
    assert res.status_code == status.HTTP_409_CONFLICT


def test_another_wallets_cancel_is_404(running):
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt('0x' + 'e' * 40)}")
    assert post(c, running, "cancel").status_code == status.HTTP_404_NOT_FOUND


# --- progress ----------------------------------------------------------------------


def run_for(m, slug, status_):
    c = cand(m, slug)
    run = FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=c.canonical_url,
        status=status_,
    )
    MigrationCandidate.objects.filter(pk=c.pk).update(run=run, state=State.QUEUED)
    return run


def test_progress_counts_every_outcome(ready_migration):
    approve(ready_migration, "post-1", "post-2", "post-3", "post-4", "post-5")
    m = ready_migration
    run_for(m, "post-1", Status.SEALED)
    run_for(m, "post-2", Status.HELD)
    run_for(m, "post-3", Status.FAILED)
    MigrationCandidate.objects.filter(pk=cand(m, "post-4").pk).update(
        state=State.EXCLUDED,
        excluded_reason=Reason.DUPLICATE,
        duplicate_of_run=FeedItemRun.objects.create(
            pipeline=m.pipeline,
            item_key="feed-post-4",
            status=Status.SEALED,
        ),
    )
    FeedItemRun.objects.create(
        pipeline=m.pipeline,
        item_key="__test__:x",
        migration=m,
        status=Status.TESTED,
    )
    FeedItemRun.objects.create(
        pipeline=m.pipeline,
        item_key="live",
        status=Status.AWAITING_SIGNER,
        queued_at=timezone.now(),
    )
    Migration.objects.filter(pk=m.pk).update(last_published_at=timezone.now())
    m.refresh_from_db()
    d = migration_to_dict(m)
    assert d["approvedCount"] == 5  # noqa: PLR2004
    assert d["approvedAt"] is not None
    p = d["progress"]
    assert p["approved"] == 5  # noqa: PLR2004
    assert p["waitingTurn"] == 1
    assert p["publishing"] == 0
    assert p["published"] == 1
    assert p["alreadyPublished"] == 1
    assert p["waitingElsewhere"] == 0
    assert p["waitingForYou"] == 1
    assert p["didntPublish"] == 1
    assert p["lastPublishedAt"] is not None
    assert p["feedAhead"] is True


# --- Premium ending ------------------------------------------------------------------


def test_premium_ending_pauses_running_republishes_and_names_them_once(
    running,
    django_capture_on_commit_callbacks,
):
    running.pipeline.enabled = True
    running.pipeline.save()
    with (
        mock.patch(PREMIUM_SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        turn_off_for_ended_subscription(MIGRATION_WALLET)
        turn_off_for_ended_subscription(MIGRATION_WALLET)
    running.refresh_from_db()
    assert running.status == Migration.Status.PAUSED
    assert running.paused_reason == Migration.PausedReason.PREMIUM_ENDED
    send.assert_called_once_with(
        wallet=MIGRATION_WALLET,
        pipeline_ids=[running.pipeline_id],
        migration_ids=[running.pk],
    )


def test_premium_ending_with_no_feed_on_still_emails_for_the_republish(
    running,
    django_capture_on_commit_callbacks,
):
    with (
        mock.patch(PREMIUM_SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        turn_off_for_ended_subscription(MIGRATION_WALLET)
    send.assert_called_once_with(
        wallet=MIGRATION_WALLET,
        pipeline_ids=[],
        migration_ids=[running.pk],
    )
    context = premium_ended_email_context([], [running.pk])
    assert context["republishes"] == ["Re-publish from ghost.test"]
    assert context["count_phrase"] == "1 Re-publish"


def test_the_ticker_pauses_for_ended_premium_through_the_same_path(
    running,
    django_capture_on_commit_callbacks,
):
    Subscription.objects.update(status="canceled")
    with (
        mock.patch(PREMIUM_SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert ticker.tick() is None
    running.refresh_from_db()
    assert running.paused_reason == Migration.PausedReason.PREMIUM_ENDED
    send.assert_called_once()


def test_premium_ended_email_lists_republishes_after_feeds(running, mailoutbox):
    running.pipeline.enabled = False
    running.pipeline.turned_off_at = timezone.now()
    running.pipeline.save()
    with mock.patch(TASKS_CUSTOMER_EMAIL, return_value=ADDRESS):
        assert send_premium_ended_email(
            wallet=MIGRATION_WALLET,
            pipeline_ids=[running.pipeline_id],
            migration_ids=[running.pk],
        )
    body = mailoutbox[0].body
    assert body.index("Field Notes") < body.index("Re-publish from ghost.test")


# --- the Re-publish emails ----------------------------------------------------------


def test_finish_and_grant_pause_email_under_the_preference(
    running,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    run_id = ticker.tick()
    FeedItemRun.objects.filter(pk=run_id).update(status=Status.SEALED)
    MigrationCandidate.objects.filter(pk=cand(running, "post-2").pk).update(
        state=State.EXCLUDED,
        excluded_reason=Reason.DUPLICATE,
        duplicate_of_run=FeedItemRun.objects.create(
            pipeline=running.pipeline,
            item_key="feed-post-2",
            status=Status.SEALED,
        ),
    )
    MigrationCandidate.objects.filter(pk=cand(running, "post-3").pk).update(
        state=State.QUEUED,
        run=FeedItemRun.objects.create(
            pipeline=running.pipeline,
            migration=running,
            item_key="https://ghost.test/post-3",
            status=Status.FAILED,
        ),
    )
    with (
        mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS),
        mock.patch(REPUBLISH_SEND, side_effect=send_republish_email),
        django_capture_on_commit_callbacks(execute=True),
    ):
        assert ticker.tick() is None
    running.refresh_from_db()
    assert running.status == Migration.Status.DONE
    assert len(mailoutbox) == 1
    mail = mailoutbox[0]
    assert mail.subject == "Re-publish from ghost.test finished"
    assert mail.to == [ADDRESS]
    assert "1 post from ghost.test is on Field Notes." in mail.body
    assert "1 was already published." in mail.body
    assert "1 didn't publish. It's waiting for you on the Re-publish tab." in mail.body
    assert (
        f"https://app.permapress.test/auto-publish/{running.pipeline_id}" in mail.body
    )
    assert mail.extra_headers["List-Unsubscribe"].startswith(
        "<https://api.permapress.test/notifications/off/",
    )
    assert mail.extra_headers["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert "migration" not in mail.body.lower()


def test_a_grant_pause_emails_once(
    running,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    PublishAutomationGrant.objects.update(status=PublishAutomationGrant.Status.REVOKED)
    with (
        mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS),
        mock.patch(REPUBLISH_SEND, side_effect=send_republish_email),
        django_capture_on_commit_callbacks(execute=True),
    ):
        ticker.tick()
        ticker.tick()
    assert len(mailoutbox) == 1
    mail = mailoutbox[0]
    assert mail.subject == "Re-publish from ghost.test paused"
    assert (
        "The Auto-publish key isn't active, so the Re-publish from ghost.test stopped "
        "after 0 of 3 posts." in " ".join(mail.body.split())
    )


def test_the_preference_off_sends_nothing(running, mailoutbox):
    NotificationPreference.objects.create(
        wallet_address=MIGRATION_WALLET,
        kind=NotificationPreference.Kind.REPUBLISH,
        unsubscribe_token="t" * 20,
        enabled=False,
    )
    with mock.patch(CUSTOMER_EMAIL, return_value=ADDRESS):
        assert not send_republish_email(migration_id=running.pk, kind="finished")
    assert mailoutbox == []


def test_no_address_sends_nothing(running, mailoutbox):
    with mock.patch(CUSTOMER_EMAIL, return_value=None):
        assert not send_republish_email(migration_id=running.pk, kind="paused")
    assert mailoutbox == []


def test_author_and_map_pauses_send_nothing(
    api,
    running,
    mailoutbox,
    django_capture_on_commit_callbacks,
):
    with (
        mock.patch(REPUBLISH_SEND) as send,
        django_capture_on_commit_callbacks(execute=True),
    ):
        post(api, running, "pause")
        post(api, running, "resume")
        running.pipeline.mapping_document = {**running.pipeline.mapping_document}
        control.pause_on_pipeline(running.pipeline, Migration.PausedReason.MAP_CHANGED)
    send.assert_not_called()
    assert mailoutbox == []


def test_republish_preference_reads_and_writes(api):
    with mock.patch(
        "permapress_api.auto_publish.views.customer_email",
        return_value=ADDRESS,
    ):
        res = api.get("/api/notifications")
        assert res.data["preferences"]["republish"] is True
        res = api.put("/api/notifications", {"republish": False}, format="json")
        assert res.status_code == status.HTTP_200_OK
        assert res.data["preferences"]["republish"] is False
        bad = api.put("/api/notifications", {"republish": "no"}, format="json")
        assert bad.status_code == status.HTTP_400_BAD_REQUEST


def test_registry_renders_both_templates_with_fixtures():
    specs = {s.slug: s for s in EMAIL_TEMPLATES}
    for slug in ("republish-finished", "republish-paused"):
        spec = specs[slug]
        html = render_to_string(spec.html_template, spec.fixture_context)
        text = render_to_string(spec.text_template, spec.fixture_context)
        assert "Re-publish" in html
        assert "Re-publish" in text
        assert "__DJANGO" not in html
        assert spec.fixture_context["pipeline_url"] in text
