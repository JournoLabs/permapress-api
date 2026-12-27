"""The author's wallet signs a Re-publish batch; only that signature approves posts."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import httpx
import pytest
from django.core.cache import cache
from django.utils import timezone
from eth_account import Account
from eth_account.messages import encode_defunct
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationApproval
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration import approval
from permapress_api.auto_publish.site_migration import linkback
from permapress_api.auto_publish.site_migration import views
from permapress_api.auto_publish.site_migration.approval import build_batch
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.linkback import LinkCheck
from permapress_api.auto_publish.site_migration.linkback import seed_uid_from_page
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import OTHER_MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.handles.chain import Target
from permapress_api.handles.chain import TargetRefusedError

pytestmark = pytest.mark.django_db

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason
UID = "0x" + "ab" * 32


@pytest.fixture(autouse=True)
def flag_on(settings):
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture(autouse=True)
def link_ok():
    with mock.patch.object(
        approval,
        "check_link",
        return_value=LinkCheck(passed=True, page_url="https://ghost.test/about/"),
    ) as patched:
        yield patched


def client_for(wallet: str) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(wallet)}")
    return c


@pytest.fixture
def key():
    return Account.create()


@pytest.fixture
def m(ready_migration, key):
    """The ready Re-publish, owned by ``key``'s wallet: Premium, granted, tested."""
    wallet = key.address.lower()
    Migration.objects.filter(pk=ready_migration.pk).update(wallet_address=wallet)
    FeedPipeline.objects.filter(pk=ready_migration.pipeline_id).update(
        wallet_address=wallet,
    )
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id="cus_k",
        status="active",
    )
    make_grant(wallet)
    FeedItemRun.objects.create(
        pipeline_id=ready_migration.pipeline_id,
        migration=ready_migration,
        item_key=f"__test__:{ready_migration.pk}",
        status=FeedItemRun.Status.TESTED,
    )
    return Migration.objects.select_related("pipeline").get(pk=ready_migration.pk)


@pytest.fixture
def api(m, key) -> APIClient:
    return client_for(key.address.lower())


def sign(key, message: str) -> str:
    signed = Account.sign_message(encode_defunct(text=message), key.key)
    return "0x" + bytes(signed.signature).hex()


def cand(m, slug) -> MigrationCandidate:
    return m.candidates.get(canonical_url=f"https://ghost.test/{slug}")


def pick(m, *slugs):
    m.selection = {"mode": "manual"}
    m.save()
    m.candidates.filter(
        canonical_url__in=[f"https://ghost.test/{s}" for s in slugs],
    ).update(picked=True)


def batch(api, m) -> dict:
    res = api.get(f"/api/migrations/{m.pk}/approval")
    assert res.status_code == status.HTTP_200_OK, res.data
    return res.data


def body_for(key, b: dict, **over) -> dict:
    out = {
        "expectedCount": b["count"],
        "listHash": b["listHash"],
        "message": b["message"],
        "signature": sign(key, b["message"]),
    }
    out.update(over)
    return out


def approve(api, m, body):
    return api.post(f"/api/migrations/{m.pk}/approve", body, format="json")


def signed_at(key, m, issued) -> dict:
    b = build_batch(m, issued.replace(microsecond=0))
    return {
        "expectedCount": b.count,
        "listHash": b.list_hash,
        "message": b.message,
        "signature": sign(key, b.message),
    }


def test_a_signed_batch_approves_exactly_its_candidates(api, m, key):
    pick(m, "post-2", "post-4")
    res = approve(api, m, body_for(key, batch(api, m)))
    assert res.status_code == status.HTTP_201_CREATED, res.data
    a = MigrationApproval.objects.get(migration=m)
    assert res.data["approval"]["id"] == a.pk
    assert res.data["approval"]["count"] == 2  # noqa: PLR2004
    assert res.data["approval"]["listHash"] == a.list_hash
    assert res.data["migration"]["status"] == "running"
    assert a.signer == key.address.lower()
    assert sorted(a.candidate_ids) == sorted(
        [cand(m, "post-2").pk, cand(m, "post-4").pk],
    )
    for slug in ("post-2", "post-4"):
        c = cand(m, slug)
        assert c.state == State.APPROVED
        assert c.approval_id == a.pk
    for slug in ("post-1", "post-3", "post-5", "undated"):
        assert cand(m, slug).state == State.INSPECTED
    m.refresh_from_db()
    assert m.status == Migration.Status.RUNNING
    assert m.approved_count == 2  # noqa: PLR2004
    assert m.approved_at is not None
    assert (
        FeedItemRun.objects.filter(migration=m)
        .exclude(
            status=FeedItemRun.Status.TESTED,
        )
        .count()
        == 0
    )


def test_the_same_signature_again_answers_200_with_the_approval(api, m, key):
    pick(m, "post-1")
    body = body_for(key, batch(api, m))
    first = approve(api, m, body)
    again = approve(api, m, body)
    assert first.status_code == status.HTTP_201_CREATED
    assert again.status_code == status.HTTP_200_OK
    assert again.data["approval"]["id"] == first.data["approval"]["id"]
    assert MigrationApproval.objects.filter(migration=m).count() == 1
    m.refresh_from_db()
    assert m.approved_count == 1


def test_another_wallets_signature_is_403(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    res = approve(api, m, body_for(Account.create(), b))
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.data["code"] == "wrong_signer"
    assert not MigrationApproval.objects.exists()


def test_a_garbled_signature_is_400(api, m, key):
    pick(m, "post-1")
    res = approve(api, m, body_for(key, batch(api, m), signature="0x1234"))
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.data["code"] == "bad_signature"


def test_a_message_without_issued_is_400(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    message = b["message"].replace("Issued:", "Sent:")
    res = approve(
        api,
        m,
        body_for(key, b, message=message, signature=sign(key, message)),
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.data["code"] == "bad_message"


def test_a_signature_past_30_minutes_is_409_expired(api, m, key):
    pick(m, "post-1")
    body = signed_at(key, m, timezone.now() - timedelta(minutes=31))
    res = approve(api, m, body)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "signature_expired"
    assert not MigrationApproval.objects.exists()


def test_a_signature_29_minutes_old_is_accepted(api, m, key):
    pick(m, "post-1")
    body = signed_at(key, m, timezone.now() - timedelta(minutes=29))
    assert approve(api, m, body).status_code == status.HTTP_201_CREATED


def test_an_issued_time_in_the_future_is_refused(api, m, key):
    pick(m, "post-1")
    body = signed_at(key, m, timezone.now() + timedelta(minutes=2))
    res = approve(api, m, body)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "signature_expired"


def test_a_new_candidate_after_signing_is_409_with_added(api, m, key):
    b = batch(api, m)
    new = MigrationCandidate.objects.create(
        migration=m,
        url="https://ghost.test/post-9/",
        canonical_url="https://ghost.test/post-9",
        discovered_by=MigrationCandidate.Source.PASTED,
        access=MigrationCandidate.Access.PUBLIC,
        state=State.INSPECTED,
    )
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "list_changed"
    assert res.data["added"] == [new.pk]
    assert res.data["removed"] == []
    assert res.data["count"] == b["count"] + 1
    assert res.data["listHash"] != b["listHash"]
    assert not MigrationApproval.objects.exists()
    assert not m.candidates.filter(state=State.APPROVED).exists()


def test_a_candidate_turned_duplicate_after_signing_is_409_with_removed(api, m, key):
    b = batch(api, m)
    c = cand(m, "post-3")
    c.state = State.EXCLUDED
    c.excluded_reason = Reason.DUPLICATE
    c.save()
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "list_changed"
    assert res.data["removed"] == [c.pk]
    assert res.data["added"] == []


def test_list_changed_after_the_cached_batch_expires_has_empty_lists(api, m, key):
    b = batch(api, m)
    cand(m, "post-3").delete()
    with mock.patch.object(approval.cache, "get", return_value=None):
        res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["added"] == []
    assert res.data["removed"] == []


def test_a_when_edit_after_signing_changes_the_list(api, m, key):
    b = batch(api, m)
    m.pipeline.publish_when = {
        "join": "all",
        "conditions": [{"field": "rss-title", "op": "contains", "value": "Post 2"}],
    }
    m.pipeline.save()
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "list_changed"
    assert res.data["count"] == 1
    assert cand(m, "post-1").pk in res.data["removed"]


def test_an_edited_message_with_the_same_hash_is_refused(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    message = b["message"].replace("Field Notes", "Someone Else")
    res = approve(
        api,
        m,
        body_for(key, b, message=message, signature=sign(key, message)),
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "list_changed"
    assert not MigrationApproval.objects.exists()


def test_a_wrong_expected_count_is_refused(api, m, key):
    pick(m, "post-1")
    res = approve(api, m, body_for(key, batch(api, m), expectedCount=7))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "list_changed"


def test_a_map_saved_after_the_last_test_is_409_needs_test(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    m.pipeline.mapping_updated_at = timezone.now() + timedelta(seconds=1)
    m.pipeline.save()
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "needs_test"


def test_approval_while_paused_is_409_paused(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    Migration.objects.filter(pk=m.pk).update(
        status=Migration.Status.PAUSED,
        paused_reason=Migration.PausedReason.AUTHOR,
    )
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "paused"


def test_approval_before_ready_is_409_not_ready(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    Migration.objects.filter(pk=m.pk).update(status=Migration.Status.INSPECTING)
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "not_ready"


def test_link_gone_is_409_and_the_same_signature_works_once_it_is_back(
    api,
    m,
    key,
    link_ok,
):
    pick(m, "post-1")
    body = body_for(key, batch(api, m))
    link_ok.return_value = LinkCheck(passed=False, reason="No link")
    res = approve(api, m, body)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "link_gone"
    assert "ghost.test" in res.data["error"]
    assert "migration" not in res.data["error"].lower()
    link_ok.return_value = LinkCheck(passed=True, page_url="https://ghost.test/")
    assert approve(api, m, body).status_code == status.HTTP_201_CREATED


@pytest.mark.parametrize(
    "error",
    [
        HostBusyError("ghost.test", 30),
        ChainUnavailableError("down"),
        FetchRefusedError("URL host is not allowed"),
        httpx.ConnectError("refused"),
        OverBudgetError("https://ghost.test/"),
    ],
)
def test_a_site_we_cant_read_is_503_and_nothing_is_approved(
    api,
    m,
    key,
    link_ok,
    error,
):
    pick(m, "post-1")
    body = body_for(key, batch(api, m))
    link_ok.side_effect = error
    res = approve(api, m, body)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.data["code"] == "link_unchecked"
    assert not MigrationApproval.objects.exists()
    assert not m.candidates.filter(state=State.APPROVED).exists()


class SlowSite:
    """ghost.test behind the real Fetcher; each read takes ``read_s``."""

    feed = "https://ghost.test/rss/"

    def __init__(self, read_s: float, posts: int = 5) -> None:
        self.read_s = read_s
        self.now = 1000.0
        self.reads: list[str] = []
        self.posts = [f"https://ghost.test/p{i}/" for i in range(posts)]
        tag = f'<link rel="alternate" type="application/rss+xml" href="{self.feed}">'
        self.pages = {
            "https://ghost.test/": f"<head>{tag}</head>",
            "https://ghost.test/about/": "<p>About</p>",
            self.feed: "<rss/>",
            **dict.fromkeys(self.posts, "<p>A post</p>"),
        }

    def sleep(self, s: float) -> None:
        self.now += s

    def fetch_text(self, url, accept=None, timeout=None):
        self.reads.append(url)
        if timeout is not None and timeout < self.read_s:
            self.now += timeout
            msg = "timed out"
            raise httpx.ReadTimeout(msg)
        self.now += self.read_s
        body = self.pages.get(url)
        found = body is not None
        return {"status": 200 if found else 404, "finalUrl": url, "body": body or ""}

    def fetcher(self, **kwargs):
        return Fetcher(clock=lambda: self.now, sleep=self.sleep, **kwargs)


@pytest.fixture
def approve_on(api, m, key, link_ok, settings):
    """Approve with the real link check reading a SlowSite."""
    settings.PERMAPRESS_SITE_HOSTS = ["permapress.xyz"]
    settings.MIGRATION_HOST_DELAY_MS = 1000
    link_ok.side_effect = linkback.check_link
    pick(m, "post-1")
    body = body_for(key, batch(api, m))

    def run(site: SlowSite):
        cache.clear()
        started = site.now
        with (
            mock.patch.object(approval, "Fetcher", site.fetcher),
            mock.patch.object(linkback.ingest_client, "fetch_text", site.fetch_text),
            mock.patch.object(
                linkback.ingest_client,
                "parse_feed_xml",
                return_value=[{"link": u} for u in site.posts],
            ),
        ):
            res = approve(api, m, body)
        return res, site.now - started

    return run


def test_a_removed_link_is_409_once_every_recent_post_is_read(approve_on):
    site = SlowSite(read_s=0.5)
    res, _took = approve_on(site)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "link_gone"
    assert set(site.posts) <= set(site.reads)


def test_a_removed_link_on_a_slow_site_is_409_inside_the_budget(approve_on):
    """The page it was on, the home page, About and the feed answer; posts run out."""
    site = SlowSite(read_s=2)
    res, took = approve_on(site)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "link_gone"
    assert set(site.posts) - set(site.reads)
    assert took <= REQUEST_BUDGET_S


def test_a_site_too_slow_to_read_its_main_pages_is_503(approve_on):
    site = SlowSite(read_s=8)
    res, took = approve_on(site)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.data["code"] == "link_unchecked"
    assert took <= REQUEST_BUDGET_S


def test_a_link_in_a_post_that_left_the_feed_still_approves(approve_on, m):
    Migration.objects.filter(pk=m.pk).update(verified_by_url="https://ghost.test/old/")
    site = SlowSite(read_s=2)
    me = "https://permapress.xyz/me"
    site.pages["https://ghost.test/old/"] = f'<p><a href="{me}">Me</a></p>'
    site.pages[me] = f'<head><meta name="permapress:seed-uid" content="{UID}"></head>'
    with mock.patch.object(
        linkback,
        "check_target",
        return_value=Target(seed_uid=UID, schema="identity"),
    ):
        res, _took = approve_on(site)
    assert res.status_code == status.HTTP_201_CREATED
    assert "https://ghost.test/" not in site.reads


def test_over_the_limit_is_409(api, m, key, settings):
    settings.MIGRATION_MAX_APPROVED = 1
    pick(m, "post-1", "post-2")
    res = approve(api, m, body_for(key, batch(api, m)))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "over_limit"


def test_without_a_grant_is_409(api, m, key):
    pick(m, "post-1")
    b = batch(api, m)
    from permapress_api.auto_publish.models import PublishAutomationGrant  # noqa: PLC0415

    PublishAutomationGrant.objects.update(
        status=PublishAutomationGrant.Status.REVOKED,
    )
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.data["code"] == "grant_inactive"


def test_a_second_batch_adds_to_the_counts_and_reruns_a_done_republish(api, m, key):
    pick(m, "post-1", "post-2")
    assert (
        approve(api, m, body_for(key, batch(api, m))).status_code
        == status.HTTP_201_CREATED
    )
    Migration.objects.filter(pk=m.pk).update(
        status=Migration.Status.DONE,
        finished_at=timezone.now(),
    )
    m.refresh_from_db()
    m.candidates.filter(state=State.INSPECTED).update(picked=False)
    pick(m, "post-3")
    b = batch(api, m)
    assert b["count"] == 1
    res = approve(api, m, body_for(key, b))
    assert res.status_code == status.HTTP_201_CREATED, res.data
    m.refresh_from_db()
    assert m.approved_count == 3  # noqa: PLR2004
    assert m.status == Migration.Status.RUNNING
    assert m.finished_at is None
    assert MigrationApproval.objects.filter(migration=m).count() == 2  # noqa: PLR2004


def test_a_republish_whose_feed_changed_publication_cant_be_approved(api, m, key):
    """A done Re-publish doesn't block the change, and can be approved again."""
    m.status = Migration.Status.DONE
    pick(m, "post-1")
    body = body_for(key, batch(api, m))
    # The signed text names the publication by its name, which can stay the same.
    FeedPipeline.objects.filter(pk=m.pipeline_id).update(
        publication_seed_uid=OTHER_MIGRATION_PUBLICATION,
    )
    res = approve(api, m, body)
    assert res.status_code == status.HTTP_409_CONFLICT, res.data
    assert res.data["code"] == "publication_changed"
    assert res.data["error"] == (
        "This Auto-publish now publishes to another publication. "
        "Start a new Re-publish for these posts."
    )
    assert not MigrationApproval.objects.exists()
    assert cand(m, "post-1").state == State.INSPECTED


def test_approve_locks_the_pipeline_before_the_republish(api, m, key, row_locks):
    """The order a save takes them in, so the two can't deadlock."""
    pick(m, "post-1")
    body = body_for(key, batch(api, m))
    row_locks.clear()
    assert approve(api, m, body).status_code == status.HTTP_201_CREATED
    assert row_locks == [("FeedPipeline", True), ("Migration", False)]


def test_approve_needs_every_field(api, m, key):
    pick(m, "post-1")
    b = body_for(key, batch(api, m))
    for field in ("listHash", "message", "signature", "expectedCount"):
        res = approve(api, m, {k: v for k, v in b.items() if k != field})
        assert res.status_code == status.HTTP_400_BAD_REQUEST, field


def test_another_wallets_republish_is_404(m, key, other_ready_migration):
    res = approve(client_for(key.address.lower()), other_ready_migration, {})
    assert res.status_code == status.HTTP_404_NOT_FOUND


# --- create checks the publication (review M6) ---------------------------------------


@pytest.fixture
def premium_api(key) -> APIClient:
    Subscription.objects.create(
        wallet_address=key.address.lower(),
        stripe_customer_id="cus_p",
        status="active",
    )
    return client_for(key.address.lower())


def create(api):
    return api.post(
        "/api/migrations",
        {"publicationSeedUid": MIGRATION_PUBLICATION, "sourceUrl": "ghost.test"},
        format="json",
    )


def test_create_refuses_a_publication_the_wallet_doesnt_hold(premium_api):
    with mock.patch.object(
        views,
        "check_target",
        side_effect=TargetRefusedError("not_yours"),
    ):
        res = create(premium_api)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.data["error"] == "That publication isn't one of yours."
    assert not Migration.objects.exists()


def test_create_refuses_an_identity_in_place_of_a_publication(premium_api):
    with mock.patch.object(
        views,
        "check_target",
        return_value=Target(seed_uid=MIGRATION_PUBLICATION, schema="identity"),
    ):
        res = create(premium_api)
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_create_is_503_when_the_chain_cant_be_read(premium_api):
    with mock.patch.object(
        views,
        "check_target",
        side_effect=ChainUnavailableError("down"),
    ):
        res = create(premium_api)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert not Migration.objects.exists()


def test_seed_uid_meta_in_the_body_does_not_count():
    meta = f'<meta name="permapress:seed-uid" content="{UID}">'
    assert seed_uid_from_page(f"<html><head>{meta}</head><body></body></html>") == UID
    assert seed_uid_from_page(f"<html><head></head><body>{meta}</body></html>") is None
    assert seed_uid_from_page(f"<html><body><p>x</p>{meta}</body></html>") is None


def test_sources_after_approval_is_409(api, m, key):
    pick(m, "post-1")
    assert (
        approve(api, m, body_for(key, batch(api, m))).status_code
        == status.HTTP_201_CREATED
    )
    res = api.post(
        f"/api/migrations/{m.pk}/sources",
        {"urls": ["https://ghost.test/post-8/"]},
        format="json",
    )
    assert res.status_code == status.HTTP_409_CONFLICT
