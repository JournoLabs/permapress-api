from __future__ import annotations

from contextlib import contextmanager
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.testers.models import Tester

pytestmark = pytest.mark.django_db

STRANGER = "0x00000000000000000000000000000000000000e5"
Reason = MigrationCandidate.Reason
State = MigrationCandidate.State


def client_for(wallet: str | None) -> APIClient:
    c = APIClient()
    if wallet:
        c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    return c


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture(autouse=True)
def publication_is_the_wallets():
    """check_target: every publication a test names is the wallet's."""
    from permapress_api.auto_publish.site_migration import views  # noqa: PLC0415
    from permapress_api.handles.chain import Target  # noqa: PLC0415

    with mock.patch.object(
        views,
        "check_target",
        side_effect=lambda _wallet, uid: Target(seed_uid=uid, schema="publication"),
    ) as patched:
        yield patched


@pytest.fixture
def queued(django_capture_on_commit_callbacks):
    """Patch a task's ``delay`` and run the request's on-commit callbacks."""

    @contextmanager
    def patch(task):
        with (
            mock.patch.object(task, "delay") as delay,
            django_capture_on_commit_callbacks(execute=True),
        ):
            yield delay

    return patch


@pytest.fixture
def premium(db):
    return Subscription.objects.create(
        wallet_address=MIGRATION_WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )


@pytest.fixture
def api(premium) -> APIClient:
    return client_for(MIGRATION_WALLET)


@pytest.fixture
def flag_off(settings):
    settings.PERMAPRESS_ENV = "production"


@pytest.fixture
def flag_testers(settings, monkeypatch):
    from permapress_api import features  # noqa: PLC0415

    flags = {**features._flags()}  # noqa: SLF001
    flags["archive-migration"] = {
        "on": ["development", "staging"],
        "testers": ["production"],
        "decision": "none yet",
    }
    monkeypatch.setattr(features, "_flags", lambda: flags)
    settings.PERMAPRESS_ENV = "production"


def create(api, **body):
    payload = {"publicationSeedUid": MIGRATION_PUBLICATION, "sourceUrl": "ghost.test"}
    payload.update(body)
    return api.post("/api/migrations", payload, format="json")


def paths(mid: int) -> list[tuple[str, str]]:
    return [
        ("post", "/api/migrations"),
        ("get", f"/api/migrations/{mid}"),
        ("post", f"/api/migrations/{mid}/verify"),
        ("get", f"/api/migrations/{mid}/candidates"),
        ("post", f"/api/migrations/{mid}/sources"),
    ]


def test_endpoints_404_where_the_flag_is_off(flag_off, api, migration):
    for method, path in paths(migration.pk):
        res = getattr(api, method)(path, {}, format="json")
        assert res.status_code == status.HTTP_404_NOT_FOUND, path


def test_tester_only_flag_404s_for_a_non_tester(flag_testers, api, migration):
    for method, path in paths(migration.pk):
        res = getattr(api, method)(path, {}, format="json")
        assert res.status_code == status.HTTP_404_NOT_FOUND, path
    assert client_for(None).get(f"/api/migrations/{migration.pk}").status_code == (
        status.HTTP_401_UNAUTHORIZED
    )
    Tester.objects.create(
        wallet_address=MIGRATION_WALLET,
        features=["archive-migration"],
    )
    assert api.get(f"/api/migrations/{migration.pk}").status_code == status.HTTP_200_OK


def test_support_token_is_refused_with_401(settings, premium, migration):
    settings.SUPPORT_JWT_SECRET = "s" * 40
    c = APIClient()
    token = sign_support_token(staff_user_id=1, wallet=MIGRATION_WALLET)
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    for method, path in paths(migration.pk):
        res = getattr(c, method)(path, {}, format="json")
        assert res.status_code == status.HTTP_401_UNAUTHORIZED, path


def test_premium_is_required_to_write(migration):
    c = client_for(MIGRATION_WALLET)
    base = f"/api/migrations/{migration.pk}"
    gated = [
        ("post", "/api/migrations"),
        ("post", f"{base}/verify"),
        ("post", f"{base}/sources"),
        ("post", f"{base}/test"),
        ("post", f"{base}/approve"),
        ("post", f"{base}/pause"),
        ("post", f"{base}/resume"),
        # Reads that serve a write: the batch to sign, and a page read off the site.
        ("get", f"{base}/approval"),
        ("get", f"{base}/sample"),
    ]
    for method, path in gated:
        res = getattr(c, method)(path, {}, format="json")
        assert res.status_code == status.HTTP_403_FORBIDDEN, path
        assert res.json() == {"error": "Premium required"}
    res = c.put(f"{base}/selection", {"mode": "all"}, format="json")
    assert res.status_code == status.HTTP_403_FORBIDDEN


def test_a_lapsed_owner_reads_cancels_then_deletes(migration):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
    )
    Migration.objects.filter(pk=migration.pk).update(pipeline=pipeline)
    c = client_for(MIGRATION_WALLET)
    base = f"/api/migrations/{migration.pk}"
    delete = f"/api/auto-publish/pipelines/{pipeline.pk}"
    assert c.delete(delete).status_code == status.HTTP_409_CONFLICT

    res = c.get("/api/migrations", {"pipelineId": pipeline.pk})
    assert res.status_code == status.HTTP_200_OK
    assert [m["id"] for m in res.json()["migrations"]] == [migration.pk]
    for path in (base, f"{base}/candidates", f"{base}/tests"):
        assert c.get(path).status_code == status.HTTP_200_OK, path

    assert c.post(f"{base}/cancel").json()["status"] == "cancelled"
    assert c.get(base).json()["status"] == "cancelled"
    assert c.delete(delete).status_code == status.HTTP_204_NO_CONTENT


def test_without_premium_another_wallets_republish_is_still_404(migration):
    c = client_for(STRANGER)
    base = f"/api/migrations/{migration.pk}"
    assert c.get("/api/migrations").json() == {"migrations": []}
    for path in (base, f"{base}/candidates", f"{base}/tests"):
        assert c.get(path).status_code == status.HTTP_404_NOT_FOUND, path


def test_create_returns_scope_phrase_and_link_back_state(api):
    res = create(api, sourceUrl="https://Ghost.test/blog")
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()
    assert body["scope"] == "https://ghost.test/blog/"
    assert body["site"] == "ghost.test/blog"
    assert body["sourceUrl"] == "https://Ghost.test/blog"
    assert body["status"] == "verifying"
    assert body["pipelineId"] is None
    assert body["feedUrl"] is None
    assert body["publicationSeedUid"] == MIGRATION_PUBLICATION
    link = body["linkBack"]
    assert link["state"] == "not_checked"
    assert link["phrase"].startswith("permapress-")
    assert link["phraseExpiresAt"]
    assert body["counts"] == {"found": 0, "inspected": 0, "excluded": {}, "total": 0}
    assert body["selection"] == {"mode": "all"}
    m = Migration.objects.get(pk=body["id"])
    assert m.wallet_address == MIGRATION_WALLET


def test_create_with_the_wallets_pipeline(api):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
    )
    body = create(api, pipelineId=pipeline.pk).json()
    assert body["pipelineId"] == pipeline.pk
    assert body["feedUrl"] == "https://ghost.test/rss/"


def test_create_refuses_a_bad_url_and_another_wallets_pipeline(api):
    res = create(api, sourceUrl="ftp://ghost.test")
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error"] == "Use an http or https address."
    assert create(api, publicationSeedUid="").status_code == status.HTTP_400_BAD_REQUEST
    theirs = FeedPipeline.objects.create(
        wallet_address=STRANGER,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://x.test/rss",
    )
    assert create(api, pipelineId=theirs.pk).status_code == status.HTTP_400_BAD_REQUEST
    other_pub = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid="0x" + "c3" * 32,
        feed_url="https://x.test/rss",
    )
    assert create(api, pipelineId=other_pub.pk).status_code == (
        status.HTTP_400_BAD_REQUEST
    )
    other_chain = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://x.test/rss",
        chain_id=1,
    )
    assert create(api, pipelineId=other_chain.pk).status_code == (
        status.HTTP_400_BAD_REQUEST
    )
    assert create(api, pipelineId="x").status_code == status.HTTP_400_BAD_REQUEST
    assert Migration.objects.count() == 0


def test_create_twice_for_one_scope_is_409_naming_the_first(api):
    first = create(api).json()
    for spelling in ("https://ghost.test", "http://www.ghost.test/"):
        again = create(api, sourceUrl=spelling)
        assert again.status_code == status.HTTP_409_CONFLICT, spelling
        assert again.json()["migrationId"] == first["id"]
    # A narrower scope on the same site is another Re-publish.
    assert create(api, sourceUrl="ghost.test/blog").status_code == (
        status.HTTP_201_CREATED
    )
    Migration.objects.filter(pk=first["id"]).update(status=Migration.Status.CANCELLED)
    assert create(api).status_code == status.HTTP_201_CREATED


def test_verify_queues_the_check_and_reissues_an_expired_phrase(api, queued):
    body = create(api).json()
    m = Migration.objects.get(pk=body["id"])
    m.linkback_phrase_expires_at = timezone.now() - timedelta(minutes=1)
    m.save()
    with queued(tasks.check_migration_link) as delay:
        res = api.post(f"/api/migrations/{m.pk}/verify", {}, format="json")
    assert res.status_code == status.HTTP_202_ACCEPTED
    delay.assert_called_once_with(m.pk)
    out = res.json()
    assert out["linkBack"]["state"] == "checking"
    assert out["linkBack"]["phrase"] != body["linkBack"]["phrase"]

    # An unexpired phrase is kept, once that check has finished.
    Migration.objects.filter(pk=m.pk).update(
        linkback_state=Migration.LinkbackState.NOT_FOUND,
    )
    with queued(tasks.check_migration_link):
        again = api.post(f"/api/migrations/{m.pk}/verify", {}, format="json").json()
    assert again["linkBack"]["phrase"] == out["linkBack"]["phrase"]


def test_verify_is_409_once_past_verifying_and_failed_goes_back(api, migration, queued):
    migration.status = Migration.Status.DISCOVERING
    migration.save()
    res = api.post(f"/api/migrations/{migration.pk}/verify", {}, format="json")
    assert res.status_code == status.HTTP_409_CONFLICT
    migration.status = Migration.Status.FAILED
    migration.failure = "Couldn't read ghost.test: the site answered 503."
    migration.save()
    with queued(tasks.check_migration_link):
        res = api.post(f"/api/migrations/{migration.pk}/verify", {}, format="json")
    assert res.status_code == status.HTTP_202_ACCEPTED
    assert res.json()["status"] == "verifying"
    assert res.json()["failure"] == ""


def test_another_wallets_migration_is_404(migration):
    Subscription.objects.create(
        wallet_address=STRANGER,
        stripe_customer_id="cus_y",
        status="active",
    )
    c = client_for(STRANGER)
    for method, path in paths(migration.pk)[1:]:
        res = getattr(c, method)(path, {}, format="json")
        assert res.status_code == status.HTTP_404_NOT_FOUND, path


def add(migration, path, *, state=State.INSPECTED, reason="", date=None, **kw):
    url = f"https://ghost.test/{path}"
    return MigrationCandidate.objects.create(
        migration=migration,
        url=url,
        canonical_url=url,
        state=state,
        excluded_reason=reason,
        date_published=date,
        **kw,
    )


def day(n: int) -> datetime:
    return datetime(2024, 1, n, 12, tzinfo=UTC)


def test_candidates_filter_by_state_reason_and_dates_and_page_by_cursor(api, migration):
    a = add(migration, "a", date=day(1))
    b = add(migration, "b", date=day(3))
    c = add(migration, "c", date=day(3))
    d = add(migration, "d", date=None)
    e = add(migration, "e", state=State.EXCLUDED, reason=Reason.PAYWALLED, date=day(2))
    f = add(migration, "f", state=State.FOUND)
    base = f"/api/migrations/{migration.pk}/candidates"

    ids = [x["id"] for x in api.get(base).json()["candidates"]]
    assert ids == [b.pk, c.pk, e.pk, a.pk, d.pk, f.pk]

    got = api.get(base, {"state": "excluded"}).json()["candidates"]
    assert [x["id"] for x in got] == [e.pk]
    got = api.get(base, {"reason": "paywalled"}).json()["candidates"]
    assert [x["id"] for x in got] == [e.pk]
    got = api.get(base, {"from": "2024-01-02", "to": "2024-01-02"}).json()["candidates"]
    assert [x["id"] for x in got] == [e.pk]

    seen = []
    page = api.get(base, {"limit": 2}).json()
    while True:
        seen += [x["id"] for x in page["candidates"]]
        if not page["next"]:
            break
        page = api.get(base, {"limit": 2, "cursor": page["next"]}).json()
    assert seen == [b.pk, c.pk, e.pk, a.pk, d.pk, f.pk]

    assert api.get(base, {"limit": 0}).status_code == status.HTTP_400_BAD_REQUEST
    assert api.get(base, {"limit": 501}).status_code == status.HTTP_400_BAD_REQUEST
    assert api.get(base, {"state": "nope"}).status_code == status.HTTP_400_BAD_REQUEST
    assert api.get(base, {"from": "soon"}).status_code == status.HTTP_400_BAD_REQUEST
    assert api.get(base, {"cursor": "!!"}).status_code == status.HTTP_400_BAD_REQUEST


def test_candidates_carry_held_name_and_duplicate_of(api, migration):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
        mapping_document={
            "version": 1,
            "sourceKind": "rss",
            "mappings": [
                {
                    "sourceId": "rss-creator",
                    "propertyName": "authors",
                    "resolve": "lookup",
                    "lookup": {"entries": []},
                },
            ],
        },
    )
    migration.pipeline = pipeline
    migration.save()
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="g",
        raw_item={"link": "https://ghost.test/a"},
        status=FeedItemRun.Status.SEALED,
        seed_uid="0x" + "ee" * 32,
    )
    add(migration, "held", author_names=["Ada Lovelace"], title="Held")
    add(
        migration,
        "dup",
        state=State.EXCLUDED,
        reason=Reason.DUPLICATE,
        duplicate_of_run=run,
    )
    got = {
        x["url"].rsplit("/", 1)[-1]: x
        for x in api.get(f"/api/migrations/{migration.pk}/candidates").json()[
            "candidates"
        ]
    }
    assert got["held"]["heldName"] == "Ada Lovelace"
    assert got["held"]["title"] == "Held"
    assert got["held"]["duplicateOf"] is None
    assert got["dup"]["heldName"] == ""
    assert got["dup"]["duplicateOf"] == {
        "runId": run.pk,
        "seedUid": run.seed_uid,
        "pipelineId": pipeline.pk,
        "by": "auto-publish",
    }


def test_candidates_refresh_when_first(api, migration):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
        publish_when={
            "join": "all",
            "conditions": [{"field": "rss-title", "op": "contains", "value": "x"}],
        },
    )
    migration.pipeline = pipeline
    migration.save()
    c = add(migration, "a", title="nothing")
    got = api.get(f"/api/migrations/{migration.pk}/candidates").json()["candidates"]
    assert got[0]["excludedReason"] == Reason.OUTSIDE_WHEN
    c.refresh_from_db()
    assert c.state == State.EXCLUDED


def passed(migration):
    migration.linkback_state = Migration.LinkbackState.PASSED
    migration.status = Migration.Status.READY
    migration.save()
    return migration


def test_sources_refuse_out_of_scope_urls_with_the_reason_and_add_nothing(
    api,
    migration,
):
    passed(migration)
    res = api.post(
        f"/api/migrations/{migration.pk}/sources",
        {
            "listingUrls": ["https://ghost.test/reading/", "https://blog.ghost.test/x"],
            "urls": ["https://cdn.example.net/a", "https://ghost.test/b"],
        },
        format="json",
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    reason = "This isn't on ghost.test. A Re-publish reads the site you linked."
    assert res.json() == {
        "refused": [
            {"url": "https://blog.ghost.test/x", "reason": reason},
            {"url": "https://cdn.example.net/a", "reason": reason},
        ],
    }
    migration.refresh_from_db()
    assert migration.discovery_cursor is None
    assert migration.status == Migration.Status.READY


def test_sources_start_discovery_for_themselves_only(api, migration, queued):
    passed(migration)
    with queued(tasks.discover_migration) as delay:
        res = api.post(
            f"/api/migrations/{migration.pk}/sources",
            {"listingUrls": ["https://ghost.test/reading/"], "urls": ["ghost.test/b"]},
            format="json",
        )
    assert res.status_code == status.HTTP_202_ACCEPTED
    assert res.json()["status"] == "discovering"
    delay.assert_called_once_with(migration.pk)
    migration.refresh_from_db()
    assert [p["source"] for p in migration.discovery_cursor["pending"]] == [
        "listing",
        "pasted",
    ]
    assert migration.discovery_cursor["pending"][1]["urls"] == ["https://ghost.test/b"]


def test_sources_while_discovering_join_the_running_cursor(api, migration, queued):
    passed(migration)
    migration.status = Migration.Status.DISCOVERING
    migration.discovery_cursor = {"pending": [{"source": "crawl"}], "current": None}
    migration.save()
    with queued(tasks.discover_migration) as delay:
        res = api.post(
            f"/api/migrations/{migration.pk}/sources",
            {"urls": ["https://ghost.test/b"]},
            format="json",
        )
    assert res.status_code == status.HTTP_202_ACCEPTED
    delay.assert_not_called()
    migration.refresh_from_db()
    assert migration.discovery_cursor["pending"] == [{"source": "crawl"}]
    assert migration.discovery_cursor["queued"] == [
        {"source": "pasted", "urls": ["https://ghost.test/b"]},
    ]


def test_sources_before_the_link_back_passes_is_409(api, migration):
    res = api.post(
        f"/api/migrations/{migration.pk}/sources",
        {"urls": ["https://ghost.test/b"]},
        format="json",
    )
    assert res.status_code == status.HTTP_409_CONFLICT


def test_sources_needs_a_list_of_urls(api, migration):
    passed(migration)
    bodies: list[dict] = [
        {},
        {"urls": "https://ghost.test/b"},
        {"urls": [3]},
        {"urls": []},
    ]
    for body in bodies:
        res = api.post(f"/api/migrations/{migration.pk}/sources", body, format="json")
        assert res.status_code == status.HTTP_400_BAD_REQUEST, body


def test_counts_match_the_candidates(api, migration):
    add(migration, "a")
    add(migration, "b")
    add(migration, "c", state=State.FOUND)
    add(migration, "d", state=State.EXCLUDED, reason=Reason.PAYWALLED)
    add(migration, "e", state=State.EXCLUDED, reason=Reason.PAYWALLED)
    add(migration, "f", state=State.EXCLUDED, reason=Reason.NOT_A_POST)
    body = api.get(f"/api/migrations/{migration.pk}").json()
    assert body["counts"] == {
        "found": 1,
        "inspected": 2,
        "excluded": {"paywalled": 2, "not_a_post": 1},
        "total": 6,
    }


def test_verify_while_a_check_runs_is_409(api, migration):
    migration.linkback_state = Migration.LinkbackState.CHECKING
    migration.save()
    res = api.post(f"/api/migrations/{migration.pk}/verify", {}, format="json")
    assert res.status_code == status.HTTP_409_CONFLICT
