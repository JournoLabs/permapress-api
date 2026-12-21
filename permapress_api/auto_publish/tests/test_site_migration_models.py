from __future__ import annotations

import pytest
from django.db import IntegrityError
from django.db import transaction

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.billing.views import capabilities

from .conftest import MIGRATION_PUBLICATION
from .conftest import MIGRATION_WALLET

pytestmark = pytest.mark.django_db


@pytest.fixture
def other_migration(db):
    return Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        source_url="https://other.test/",
        scope="https://other.test/",
    )


@pytest.fixture
def pipeline(db):
    return FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
    )


def test_migration_defaults(migration):
    assert migration.status == Migration.Status.VERIFYING
    assert migration.linkback_state == "not_checked"
    assert migration.selection == {"mode": "all"}
    assert migration.pipeline is None
    assert migration.dry_run is False


def test_candidate_canonical_url_is_unique_per_migration(migration):
    MigrationCandidate.objects.create(
        migration=migration,
        url="https://ghost.test/a/",
        canonical_url="https://ghost.test/a",
    )
    with pytest.raises(IntegrityError), transaction.atomic():
        MigrationCandidate.objects.create(
            migration=migration,
            url="https://ghost.test/a",
            canonical_url="https://ghost.test/a",
        )


def test_same_canonical_url_in_two_migrations_is_allowed(migration, other_migration):
    for m in (migration, other_migration):
        MigrationCandidate.objects.create(
            migration=m,
            url="https://ghost.test/a/",
            canonical_url="https://ghost.test/a",
        )
    assert MigrationCandidate.objects.count() == 2  # noqa: PLR2004
    c = MigrationCandidate.objects.first()
    assert c.state == "found"
    assert c.excluded_reason == ""


def test_feed_item_run_can_name_its_migration(pipeline, migration):
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="k",
        migration=migration,
    )
    assert list(migration.runs.all()) == [run]
    migration.pipeline = pipeline
    migration.save()
    assert list(pipeline.migrations.all()) == [migration]


def test_migrations_on_another_chain_are_not_on_this_chain(settings, migration):
    assert Migration.objects.on_this_chain().filter(pk=migration.pk).exists()
    settings.CHAIN_ID = migration.chain_id + 1
    assert not Migration.objects.on_this_chain().filter(pk=migration.pk).exists()


def test_capability_follows_the_flag(settings):
    settings.PERMAPRESS_ENV = "production"
    assert "archive-migration" not in capabilities()
    settings.PERMAPRESS_ENV = "staging"
    assert "archive-migration" in capabilities()


def test_settings_have_defaults(settings):
    assert settings.MIGRATION_MAX_CANDIDATES == 2000  # noqa: PLR2004
    assert settings.MIGRATION_HOST_DELAY_MS == 1000  # noqa: PLR2004
    assert settings.MIGRATION_MAX_CRAWL_PAGES == 200  # noqa: PLR2004
    assert f"www.{settings.PERMAPRESS_DOMAIN}" in settings.PERMAPRESS_SITE_HOSTS


# --- plan 3: approval ----------------------------------------------------------------


def _approval(m, list_hash="a" * 64, **kw):
    from permapress_api.auto_publish.models import MigrationApproval  # noqa: PLC0415

    return MigrationApproval.objects.create(
        migration=m,
        list_hash=list_hash,
        candidate_ids=[],
        held_names=[],
        message="PermaPress: publish 0 posts",
        signature="0x" + "1" * 130,
        signer=MIGRATION_WALLET,
        issued_at=m.created_at,
        **kw,
    )


def test_one_approval_per_list_hash(ready_migration):
    _approval(ready_migration)
    with pytest.raises(IntegrityError), transaction.atomic():
        _approval(ready_migration)
    _approval(ready_migration, list_hash="b" * 64)


def test_a_candidate_names_its_approval(ready_migration):
    approval = _approval(ready_migration)
    c = ready_migration.candidates.first()
    c.approval = approval
    c.save()
    assert list(approval.candidates.all()) == [c]
    assert approval.stand_in_names == []


def test_new_migration_fields_default_to_null(migration):
    for name in (
        "paused_at",
        "last_started_at",
        "last_published_at",
        "finished_at",
        "cancelled_at",
        "report",
        "reported_at",
    ):
        assert getattr(migration, name) is None, name
    assert Migration.PausedReason.MAP_CHANGED == "map_changed"
    assert set(Migration.PausedReason.values) == {
        "author",
        "premium_ended",
        "grant_inactive",
        "map_changed",
    }
    assert FeedPipeline._meta.get_field("mapping_updated_at").null  # noqa: SLF001


def test_republish_is_a_notification_kind():
    from permapress_api.auto_publish.models import NotificationPreference  # noqa: PLC0415

    assert NotificationPreference.Kind.REPUBLISH == "republish"
    assert NotificationPreference.Kind.REPUBLISH.label == "Re-publish"


def test_max_approved_settings_have_defaults(settings):
    assert settings.MIGRATION_MAX_APPROVED == 500  # noqa: PLR2004
    assert settings.MIGRATION_MAX_APPROVED_PER_WALLET == 2000  # noqa: PLR2004


def test_ready_migration_fixture_has_six_inspected_posts(ready_migration):
    inspected = ready_migration.candidates.filter(state="inspected")
    assert inspected.count() == 6  # noqa: PLR2004
    assert inspected.filter(date_published__isnull=True).count() == 1
    assert ready_migration.pipeline.publication_name == "Field Notes"
