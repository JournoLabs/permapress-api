"""Staff tools for a Re-publish in the admin."""

from __future__ import annotations

from http import HTTPStatus
from unittest import mock

import pytest
from django.contrib.auth.models import Permission
from django.core.cache import cache
from django.utils import timezone

from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration import inspect
from permapress_api.users.tests.factories import UserFactory

pytestmark = pytest.mark.django_db

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
CHANGELIST = "/admin/auto_publish/migration/"


@pytest.fixture(autouse=True)
def fresh_cache():
    cache.clear()


def act(admin_client, action, *ids):
    return admin_client.post(
        CHANGELIST,
        {"action": action, "_selected_action": [str(i) for i in ids]},
        follow=True,
    )


def test_admin_restarts_a_failed_discovery(admin_client, migration):
    Migration.objects.filter(pk=migration.pk).update(
        status=Migration.Status.FAILED,
        failure="Couldn't read ghost.test: it timed out.",
        linkback_state=Migration.LinkbackState.PASSED,
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.discover_migration.delay",
    ) as delay:
        res = act(admin_client, "start_discovery_again", migration.pk)
    assert res.status_code == 200  # noqa: PLR2004
    migration.refresh_from_db()
    assert migration.status == Migration.Status.DISCOVERING
    assert migration.failure == ""
    delay.assert_called_once_with(migration.pk)


def test_admin_leaves_a_failed_link_back_alone(admin_client, migration):
    Migration.objects.filter(pk=migration.pk).update(
        status=Migration.Status.FAILED,
        linkback_state=Migration.LinkbackState.FAILED,
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.discover_migration.delay",
    ) as delay:
        act(admin_client, "start_discovery_again", migration.pk)
    delay.assert_not_called()
    migration.refresh_from_db()
    assert migration.status == Migration.Status.FAILED


def test_admin_reinspects_unreadable_candidates(admin_client, ready_migration):
    m = ready_migration
    first = m.candidates.order_by("pk").first()
    MigrationCandidate.objects.filter(pk=first.pk).update(
        state=State.EXCLUDED,
        excluded_reason=Reason.UNREADABLE,
        inspect_tries=3,
        inspect_error="Couldn't read this page on ghost.test.",
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.inspect_migration.delay",
    ) as delay:
        act(admin_client, "inspect_unreadable_again", m.pk)
    first.refresh_from_db()
    assert first.state == State.FOUND
    assert first.excluded_reason == Reason.NONE
    assert first.inspect_tries == 0
    assert first.inspect_error == ""
    m.refresh_from_db()
    assert m.status == Migration.Status.INSPECTING
    delay.assert_called_once_with(m.pk)


def test_admin_reinspects_only_a_ready_migration(admin_client, ready_migration):
    Migration.objects.filter(pk=ready_migration.pk).update(
        status=Migration.Status.RUNNING,
    )
    with mock.patch(
        "permapress_api.auto_publish.tasks.inspect_migration.delay",
    ) as delay:
        act(admin_client, "inspect_unreadable_again", ready_migration.pk)
    delay.assert_not_called()


@pytest.mark.parametrize(
    ("codenames", "offered"),
    [(["view_migration"], False), (["view_migration", "change_migration"], True)],
)
def test_restart_actions_need_change_permission(
    client,
    ready_migration,
    codenames,
    *,
    offered,
):
    user = UserFactory.create(is_staff=True)
    user.user_permissions.set(Permission.objects.filter(codename__in=codenames))
    client.force_login(user)
    page = client.get(CHANGELIST)
    assert page.status_code == HTTPStatus.OK
    for action in ("start_discovery_again", "inspect_unreadable_again"):
        assert (action in page.text) is offered
    failed = Migration.objects.create(
        wallet_address=ready_migration.wallet_address,
        publication_seed_uid=ready_migration.publication_seed_uid,
        source_url="https://other.test/",
        scope="https://other.test/",
        status=Migration.Status.FAILED,
        linkback_state=Migration.LinkbackState.PASSED,
    )
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.delay",
        ) as discover,
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.delay",
        ) as reinspect,
    ):
        act(client, "start_discovery_again", failed.pk)
        act(client, "inspect_unreadable_again", ready_migration.pk)
    assert discover.called is offered
    assert reinspect.called is offered


def test_admin_lists_approvals_read_only(admin_client, ready_migration):
    MigrationApproval.objects.create(
        migration=ready_migration,
        list_hash="a" * 64,
        candidate_ids=[],
        message="Approve 0 posts",
        signer="",
        issued_at=timezone.now(),
    )
    res = admin_client.get(
        f"/admin/auto_publish/migrationapproval/?migration__id__exact={ready_migration.pk}",
    )
    assert res.status_code == 200  # noqa: PLR2004
    assert "a" * 12 in res.text
    assert (
        admin_client.get("/admin/auto_publish/migrationapproval/add/").status_code
        == HTTPStatus.FORBIDDEN
    )


def test_inspect_gives_up_after_five_errors_in_a_row(migration):
    Migration.objects.filter(pk=migration.pk).update(status=Migration.Status.INSPECTING)
    with (
        mock.patch.object(inspect, "inspect_pass", side_effect=RuntimeError("db gone")),
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.apply_async",
        ) as again,
    ):
        for _ in range(5):
            inspect.run_task(migration.pk)
        assert again.call_count == 5  # noqa: PLR2004
        migration.refresh_from_db()
        assert migration.status == Migration.Status.INSPECTING
        inspect.run_task(migration.pk)
    assert again.call_count == 5  # noqa: PLR2004
    migration.refresh_from_db()
    assert migration.status == Migration.Status.FAILED
    assert migration.failure == "Couldn't finish reading ghost.test."


def test_a_pass_that_finishes_clears_the_error_count(migration):
    Migration.objects.filter(pk=migration.pk).update(status=Migration.Status.INSPECTING)
    with mock.patch("permapress_api.auto_publish.tasks.inspect_migration.apply_async"):
        with mock.patch.object(inspect, "inspect_pass", side_effect=RuntimeError("x")):
            for _ in range(4):
                inspect.run_task(migration.pk)
        with (
            mock.patch.object(inspect, "inspect_pass", return_value=0.0),
            mock.patch(
                "permapress_api.auto_publish.tasks.inspect_migration.delay",
            ),
        ):
            inspect.run_task(migration.pk)
        with mock.patch.object(inspect, "inspect_pass", side_effect=RuntimeError("x")):
            for _ in range(4):
                inspect.run_task(migration.pk)
    migration.refresh_from_db()
    assert migration.status == Migration.Status.INSPECTING
