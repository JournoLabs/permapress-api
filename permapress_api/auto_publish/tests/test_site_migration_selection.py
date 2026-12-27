"""Which posts a Re-publish publishes, and the batch the wallet signs."""

from __future__ import annotations

import copy
import hashlib
from datetime import UTC
from datetime import datetime
from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.approval import approval_message
from permapress_api.auto_publish.site_migration.approval import blockers
from permapress_api.auto_publish.site_migration.approval import build_batch
from permapress_api.auto_publish.site_migration.approval import limits
from permapress_api.auto_publish.site_migration.approval import list_hash
from permapress_api.auto_publish.site_migration.approval import publication_label
from permapress_api.auto_publish.site_migration.approval import resolve_selection
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
ISSUED = datetime(2026, 12, 18, 14, 31, 7, tzinfo=UTC)
HASH = "9b3e" + "0" * 56 + "c41d"


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def api(db) -> APIClient:
    Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(MIGRATION_WALLET)}")
    return c


def urls(cands) -> list[str]:
    return [c.canonical_url for c in cands]


def cand(m, slug):
    return m.candidates.get(canonical_url=f"https://ghost.test/{slug}")


def mark_tested(m):
    FeedItemRun.objects.create(
        pipeline=m.pipeline,
        migration=m,
        item_key=f"__test__:{m.pk}",
        status=FeedItemRun.Status.TESTED,
    )


def select(m, **selection):
    m.selection = selection
    m.save()


def test_all_selects_every_inspected_post(ready_migration):
    c = cand(ready_migration, "post-3")
    c.state = State.EXCLUDED
    c.excluded_reason = Reason.ACCESS_UNKNOWN
    c.save()
    got = resolve_selection(ready_migration)
    assert urls(got) == sorted(urls(got))
    assert len(got) == 5  # noqa: PLR2004
    assert c not in got


def test_a_window_is_inclusive_and_leaves_undated_out(ready_migration):
    select(ready_migration, mode="window", **{"from": "2021-01-02", "to": "2021-01-04"})
    assert urls(resolve_selection(ready_migration)) == [
        "https://ghost.test/post-2",
        "https://ghost.test/post-3",
        "https://ghost.test/post-4",
    ]


def test_manual_takes_picks_including_unknown_access(ready_migration):
    unknown = cand(ready_migration, "post-1")
    unknown.state = State.EXCLUDED
    unknown.excluded_reason = Reason.ACCESS_UNKNOWN
    unknown.picked = True
    unknown.save()
    picked = cand(ready_migration, "post-5")
    picked.picked = True
    picked.save()
    dup = cand(ready_migration, "post-2")
    dup.state = State.EXCLUDED
    dup.excluded_reason = Reason.DUPLICATE
    dup.picked = True
    dup.save()
    select(ready_migration, mode="manual")
    assert urls(resolve_selection(ready_migration)) == [
        "https://ghost.test/post-1",
        "https://ghost.test/post-5",
    ]


def test_selection_put_sets_mode_and_picks(api, ready_migration):
    a, b = cand(ready_migration, "post-1"), cand(ready_migration, "post-2")
    url = f"/api/migrations/{ready_migration.pk}/selection"
    res = api.put(url, {"mode": "manual", "picked": [a.pk, b.pk]}, format="json")
    assert res.status_code == status.HTTP_200_OK, res.content
    assert res.json()["selection"] == {"mode": "manual"}
    assert res.json()["selectionCounts"]["selected"] == 2  # noqa: PLR2004
    res = api.put(url, {"mode": "manual", "picked": [b.pk]}, format="json")
    a.refresh_from_db()
    assert not a.picked
    assert res.json()["selectionCounts"]["selected"] == 1
    res = api.put(
        url,
        {"mode": "window", "from": "2021-01-01", "to": "2021-01-02"},
        format="json",
    )
    assert res.json()["selection"] == {
        "mode": "window",
        "from": "2021-01-01",
        "to": "2021-01-02",
    }
    assert res.json()["selectionCounts"] == {
        "selected": 2,
        "undated": 1,
        "unknownPicked": 0,
    }
    for bad in (
        {"mode": "window", "from": "2021-01-05", "to": "2021-01-01"},
        {"mode": "window", "from": "Jan 1"},
        {"mode": "sometimes"},
        {"mode": "manual", "picked": "all"},
    ):
        assert api.put(url, bad, format="json").status_code == 400, bad  # noqa: PLR2004


def test_a_paywalled_pick_is_refused(api, ready_migration, other_ready_migration):
    c = cand(ready_migration, "post-1")
    c.state = State.EXCLUDED
    c.excluded_reason = Reason.PAYWALLED
    c.access = MigrationCandidate.Access.PAYWALLED
    c.save()
    url = f"/api/migrations/{ready_migration.pk}/selection"
    res = api.put(url, {"mode": "manual", "picked": [c.pk]}, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    other = other_ready_migration.candidates.first()
    res = api.put(url, {"mode": "manual", "picked": [other.pk]}, format="json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_selection_is_refused_before_ready(api, ready_migration):
    ready_migration.status = Migration.Status.INSPECTING
    ready_migration.save()
    res = api.put(
        f"/api/migrations/{ready_migration.pk}/selection",
        {"mode": "all"},
        format="json",
    )
    assert res.status_code == status.HTTP_409_CONFLICT


def test_approved_candidates_are_never_in_a_new_batch(ready_migration):
    for slug in ("post-1", "post-2"):
        c = cand(ready_migration, slug)
        c.state = State.APPROVED
        c.picked = True
        c.save()
    c = cand(ready_migration, "post-3")
    c.state = State.QUEUED
    c.picked = True
    c.save()
    assert len(resolve_selection(ready_migration)) == 3  # noqa: PLR2004
    select(ready_migration, mode="manual")
    assert resolve_selection(ready_migration) == []


def test_list_hash_is_sha256_of_sorted_urls():
    assert (
        list_hash(["https://b.test/2", "https://b.test/1"])
        == hashlib.sha256(
            b"https://b.test/1\nhttps://b.test/2",
        ).hexdigest()
    )


def test_message_is_the_drafted_text(ready_migration):
    text = approval_message(
        count=5,
        site="ghost.test",
        publication="Field Notes",
        migration_id=ready_migration.pk,
        list_hash=HASH,
        issued_at=ISSUED,
        stand_ins=0,
    )
    assert text == (
        "PermaPress: publish 5 posts\n"
        "\n"
        "I approve publishing 5 posts from ghost.test\n"
        "to Field Notes. Each becomes a public, permanent\n"
        "record.\n"
        "\n"
        f"Re-publish: {ready_migration.pk}\n"
        f"List: {HASH} (SHA-256 of the post addresses)\n"
        "Issued: 2026-12-18T14:31:07Z\n"
        "\n"
        "Signing costs nothing."
    )
    one = approval_message(
        count=1,
        site="ghost.test",
        publication="Field Notes",
        migration_id=7,
        list_hash=HASH,
        issued_at=ISSUED,
        stand_ins=1,
    )
    assert one.startswith("PermaPress: publish 1 post\n\nI approve publishing 1 post ")
    assert "record. It publishes 1 new stand-in name.\n" in one


def test_batch_names_the_publication_and_caches_its_ids(ready_migration):
    batch = build_batch(ready_migration, ISSUED)
    assert batch.count == 6  # noqa: PLR2004
    assert batch.canonical_urls == sorted(batch.canonical_urls)
    assert batch.list_hash == list_hash(batch.canonical_urls)
    assert batch.stand_in_names == []
    assert "to Field Notes." in batch.message
    assert f"List: {batch.list_hash} " in batch.message
    ready_migration.pipeline.publication_name = ""
    ready_migration.pipeline.save()
    batch = build_batch(ready_migration, ISSUED)
    assert f"to {MIGRATION_PUBLICATION}." in batch.message
    from django.core.cache import cache  # noqa: PLC0415

    key = f"migration:batch:{ready_migration.pk}:{batch.list_hash}"
    assert cache.get(key) == batch.candidate_ids


def test_the_label_never_names_the_feeds_new_publication(ready_migration):
    pipeline = ready_migration.pipeline
    pipeline.publication_seed_uid = OTHER_MIGRATION_PUBLICATION
    pipeline.publication_name = "Another"
    pipeline.save()
    assert publication_label(ready_migration) == MIGRATION_PUBLICATION


def test_held_names_count_posts_per_name(ready_migration):
    pipeline = ready_migration.pipeline
    doc = copy.deepcopy(REPUBLISH_MAP)
    doc["mappings"].append(
        {
            "sourceId": "rss-creator",
            "propertyName": "authors",
            "resolve": "lookup",
            "lookup": {"entries": []},
        },
    )
    pipeline.mapping_document = doc
    pipeline.save()
    c = cand(ready_migration, "post-1")
    c.author_names = ["M. Ruiz"]
    c.save()
    batch = build_batch(ready_migration, ISSUED)
    assert batch.held_names == [
        {"name": "Ada Lovelace", "count": 5},
        {"name": "M. Ruiz", "count": 1},
    ]


def test_blockers_name_what_approval_waits_for(ready_migration, grant):
    batch = build_batch(ready_migration, ISSUED)
    assert blockers(ready_migration, batch) == ["needs_test"]
    mark_tested(ready_migration)
    assert blockers(ready_migration, batch) == []
    grant.status = "revoked"
    grant.save()
    assert blockers(ready_migration, batch) == ["grant_inactive"]
    ready_migration.status = Migration.Status.PAUSED
    select(ready_migration, mode="manual")
    empty = build_batch(ready_migration, ISSUED)
    assert blockers(ready_migration, empty) == [
        "paused",
        "nothing_selected",
        "grant_inactive",
    ]


def test_a_map_change_after_the_test_needs_another(ready_migration, grant):
    mark_tested(ready_migration)
    ready_migration.pipeline.mapping_updated_at = timezone.now() + timedelta(seconds=1)
    ready_migration.pipeline.save()
    batch = build_batch(ready_migration, ISSUED)
    assert blockers(ready_migration, batch) == ["needs_test"]


def test_limits_count_the_wallets_last_30_days(ready_migration, settings, grant):
    settings.MIGRATION_MAX_APPROVED = 10
    settings.MIGRATION_MAX_APPROVED_PER_WALLET = 8
    other = Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        source_url="https://blog.test/",
        scope="https://blog.test/",
    )
    for days, n, hash_ in ((3, 4, "a"), (40, 100, "b")):
        MigrationApproval.objects.create(
            migration=other,
            list_hash=hash_ * 64,
            candidate_ids=list(range(n)),
            message="m",
            issued_at=timezone.now(),
            created_at=timezone.now() - timedelta(days=days),
        )
    ready_migration.approved_count = 3
    ready_migration.save()
    assert limits(ready_migration) == {
        "perMigration": 10,
        "perWallet": 8,
        "remaining": 4,
    }
    mark_tested(ready_migration)
    batch = build_batch(ready_migration, ISSUED)
    assert batch.count == 6  # noqa: PLR2004
    assert blockers(ready_migration, batch) == ["over_limit"]


def test_approval_endpoint_returns_the_batch(api, ready_migration, grant):
    mark_tested(ready_migration)
    res = api.get(f"/api/migrations/{ready_migration.pk}/approval")
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["count"] == 6  # noqa: PLR2004
    assert body["listHash"] == list_hash(body["canonicalUrls"])
    assert len(body["candidateIds"]) == 6  # noqa: PLR2004
    assert body["blockers"] == []
    assert body["testedSinceMapChange"] is True
    assert body["standInNames"] == []
    assert body["heldNames"] == []
    issued = datetime.fromisoformat(body["issuedAt"].replace("Z", "+00:00"))
    assert issued.microsecond == 0
    assert f"Issued: {body['issuedAt']}" in body["message"]
    assert body["limits"]["remaining"] == 500  # noqa: PLR2004


def test_candidate_rows_say_whether_they_are_selected(api, ready_migration):
    select(ready_migration, mode="window", **{"from": "2021-01-05", "to": "2021-01-05"})
    res = api.get(f"/api/migrations/{ready_migration.pk}/candidates")
    rows = {r["canonicalUrl"]: r for r in res.json()["candidates"]}
    assert rows["https://ghost.test/post-5"]["selected"] is True
    assert rows["https://ghost.test/post-1"]["selected"] is False
    assert rows["https://ghost.test/post-1"]["approvalId"] is None
    assert rows["https://ghost.test/post-1"]["run"] is None


def test_selection_sets_the_republish_author_rule(api, ready_migration):
    url = f"/api/migrations/{ready_migration.pk}/selection"
    res = api.put(
        url,
        {
            "mode": "all",
            "unassignedAuthor": "as_identity",
            "unassignedAuthorRef": "0xhouse",
            "unassignedAuthorName": "Field Notes staff",
        },
        format="json",
    )
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["unassignedAuthor"] == "as_identity"
    assert body["unassignedAuthorRef"] == "0xhouse"
    assert body["unassignedAuthorName"] == "Field Notes staff"
    ready_migration.refresh_from_db()
    assert ready_migration.unassigned_author == "as_identity"
    # null goes back to the pipeline's rule
    res = api.put(url, {"mode": "all", "unassignedAuthor": None}, format="json")
    assert res.json()["unassignedAuthor"] is None
    ready_migration.refresh_from_db()
    assert ready_migration.unassigned_author == ""


def test_selection_refuses_as_stand_in_until_0251(api, ready_migration):
    res = api.put(
        f"/api/migrations/{ready_migration.pk}/selection",
        {"mode": "all", "unassignedAuthor": "as_stand_in"},
        format="json",
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
