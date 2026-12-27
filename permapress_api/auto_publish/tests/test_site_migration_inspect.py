from __future__ import annotations

from datetime import UTC
from datetime import datetime
from unittest import mock

import pytest

from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.derive_assemble import source_value
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.publish_when import item_field_value
from permapress_api.auto_publish.site_migration import inspect as inspect_mod
from permapress_api.auto_publish.site_migration.fetching import Fetched
from permapress_api.auto_publish.site_migration.fetching import HostBusyError
from permapress_api.auto_publish.site_migration.inspect import apply_inspect
from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item
from permapress_api.auto_publish.site_migration.inspect import duplicate_of
from permapress_api.auto_publish.site_migration.inspect import held_name
from permapress_api.auto_publish.site_migration.inspect import refresh_when
from permapress_api.auto_publish.tasks import inspect_migration
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page

pytestmark = pytest.mark.django_db

Reason = MigrationCandidate.Reason
State = MigrationCandidate.State


def page(**kw) -> dict:
    return {
        "canonicalUrl": None,
        "ogType": "article",
        "jsonLdTypes": ["Article"],
        "isPost": True,
        "title": "A post",
        "datePublished": "2024-03-01T09:00:00Z",
        "authors": ["Ada Lovelace"],
        "featureImageUrl": "https://ghost.test/img/a.png",
        "tags": ["Council"],
        "wordEstimate": 800,
        "statedWords": None,
        "imageCount": 2,
        "access": "public",
        "accessSignal": "",
        "feedUrls": [],
        **kw,
    }


def fetched(url: str, status: int = 200, final_url: str | None = None, **kw):
    ok = 200 <= status < 300  # noqa: PLR2004
    return Fetched(url, final_url or url, status, "", "", page(**kw) if ok else None)


@pytest.fixture
def pipeline(db):
    return FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/rss/",
    )


@pytest.fixture
def m(migration, pipeline):
    migration.pipeline = pipeline
    migration.status = Migration.Status.INSPECTING
    migration.save()
    return migration


def cand(migration, path: str, **kw) -> MigrationCandidate:
    url = f"https://ghost.test/{path}"
    return MigrationCandidate.objects.create(
        migration=migration,
        url=url + "/",
        canonical_url=url,
        discovered_by="sitemap",
        **kw,
    )


def test_a_public_post_is_inspected_with_its_fields(m):
    c = cand(m, "a-post")
    apply_inspect(c, fetched(c.url), 120)
    c.refresh_from_db()
    assert c.state == State.INSPECTED
    assert c.excluded_reason == ""
    assert c.title == "A post"
    assert c.date_published == datetime(2024, 3, 1, 9, tzinfo=UTC)
    assert c.date_published_raw == "2024-03-01T09:00:00Z"
    assert c.author_names == ["Ada Lovelace"]
    assert c.feature_image_url == "https://ghost.test/img/a.png"
    assert c.word_estimate == 800  # noqa: PLR2004
    assert c.image_count == 2  # noqa: PLR2004
    assert c.tags == ["Council"]
    assert c.access == "public"
    assert c.inspected_ms == 120  # noqa: PLR2004
    assert c.inspected_at is not None


def test_a_date_only_and_no_date(m):
    c = cand(m, "a")
    apply_inspect(c, fetched(c.url, datePublished="2021-05-05"), 1)
    assert c.date_published == datetime(2021, 5, 5, tzinfo=UTC)
    d = cand(m, "b")
    apply_inspect(d, fetched(d.url, datePublished=None), 1)
    assert d.date_published is None
    assert d.date_published_raw == ""
    assert d.state == State.INSPECTED


def test_a_404_is_unreadable_with_the_reason_naming_the_site(m):
    c = cand(m, "gone")
    apply_inspect(c, fetched(c.url, 404), 5)
    assert c.state == State.EXCLUDED
    assert c.excluded_reason == Reason.UNREADABLE
    assert c.inspect_error == "The page is gone from ghost.test (404)."
    d = cand(m, "hidden/x")
    apply_inspect(d, fetched(d.url, 0), 0)
    assert d.excluded_reason == Reason.UNREADABLE
    assert "robots.txt" in d.inspect_error
    e = cand(m, "busy")
    apply_inspect(e, fetched(e.url, 503), 0)
    assert e.inspect_error == "ghost.test didn't answer (503)."


def test_a_page_that_isnt_a_post_is_excluded(m):
    c = cand(m, "topics")
    apply_inspect(c, fetched(c.url, isPost=False, ogType="website"), 1)
    assert c.excluded_reason == Reason.NOT_A_POST


def test_paywalled_and_unknown_get_their_reasons(m):
    c = cand(m, "paid")
    apply_inspect(c, fetched(c.url, access="paywalled", accessSignal=".paywall"), 1)
    assert c.excluded_reason == Reason.PAYWALLED
    assert c.access_signal == ".paywall"
    d = cand(m, "short")
    apply_inspect(d, fetched(d.url, access="unknown", accessSignal="short-body"), 1)
    assert d.excluded_reason == Reason.ACCESS_UNKNOWN


def test_a_duplicate_canonical_in_the_migration_keeps_the_first(m):
    first = cand(m, "a")
    copy = cand(m, "a-copy")
    apply_inspect(copy, fetched(copy.url, canonicalUrl="https://ghost.test/a/"), 1)
    assert copy.state == State.EXCLUDED
    assert copy.excluded_reason == Reason.DUPLICATE
    assert copy.duplicate_of_candidate == first
    assert copy.canonical_url == "https://ghost.test/a-copy"


def test_a_page_canonical_not_yet_held_takes_over(m):
    c = cand(m, "old/a")
    apply_inspect(c, fetched(c.url, canonicalUrl="https://ghost.test/a/"), 1)
    assert c.state == State.INSPECTED
    assert c.canonical_url == "https://ghost.test/a"


def test_a_redirect_is_judged_by_where_it_ends(m):
    target = cand(m, "a")
    old = cand(m, "old/a")
    apply_inspect(old, fetched(old.url, final_url="https://ghost.test/a/"), 1)
    assert old.excluded_reason == Reason.DUPLICATE
    assert old.duplicate_of_candidate == target


def run_for(pipeline, link, status=FeedItemRun.Status.SEALED, **kw):
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=kw.pop("item_key", "guid-1"),
        raw_item={"link": link},
        status=status,
        seed_uid="0x" + "ee" * 32,
        **kw,
    )


def test_a_post_sealed_by_another_pipeline_for_the_publication_is_a_duplicate(m):
    other = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/other.xml",
    )
    run = run_for(other, "http://www.ghost.test/a-post/?utm_source=rss")
    c = cand(m, "a-post")
    assert duplicate_of(c) == run
    apply_inspect(c, fetched(c.url), 1)
    assert c.excluded_reason == Reason.DUPLICATE
    assert c.duplicate_of_run == run


def test_a_queued_or_publishing_run_is_a_duplicate_and_item_key_is_the_fallback(m):
    run = run_for(
        m.pipeline,
        "",
        status=FeedItemRun.Status.AWAITING_SIGNER,
        item_key="https://ghost.test/b",
    )
    c = cand(m, "b")
    assert duplicate_of(c) == run


def test_a_run_on_another_publication_or_chain_is_not_a_duplicate(m, settings):
    elsewhere = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid="0x" + "c3" * 32,
        feed_url="https://ghost.test/x.xml",
    )
    run_for(elsewhere, "https://ghost.test/a-post/")
    other_chain = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/y.xml",
        chain_id=1,
    )
    run_for(other_chain, "https://ghost.test/a-post/")
    someone = FeedPipeline.objects.create(
        wallet_address="0x00000000000000000000000000000000000000e5",
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url="https://ghost.test/z.xml",
    )
    run_for(someone, "https://ghost.test/a-post/")
    c = cand(m, "a-post")
    assert duplicate_of(c) is None


def feed_now_publishes_elsewhere(pipeline):
    pipeline.publication_seed_uid = "0x" + "c3" * 32
    pipeline.save()


def republish_on_another_feed(m, publication=MIGRATION_PUBLICATION):
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=publication,
        feed_url="https://ghost.test/other.xml",
    )
    return Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=publication,
        pipeline=pipeline,
        source_url=m.source_url,
        scope=m.scope,
    )


def test_a_republish_run_counts_for_the_publication_it_was_signed_for(m):
    run = run_for(m.pipeline, "https://ghost.test/a-post/", migration=m)
    feed_now_publishes_elsewhere(m.pipeline)
    same = republish_on_another_feed(m)
    assert duplicate_of(cand(same, "a-post")) == run
    new = republish_on_another_feed(m, m.pipeline.publication_seed_uid)
    assert duplicate_of(cand(new, "a-post")) is None


def test_a_sealed_feed_run_counts_for_the_publication_it_was_sealed_to(m):
    run = run_for(
        m.pipeline,
        "https://ghost.test/a-post/",
        property_bag={"publication": MIGRATION_PUBLICATION},
    )
    feed_now_publishes_elsewhere(m.pipeline)
    same = republish_on_another_feed(m)
    assert duplicate_of(cand(same, "a-post")) == run
    new = republish_on_another_feed(m, m.pipeline.publication_seed_uid)
    assert duplicate_of(cand(new, "a-post")) is None


def test_a_failed_run_is_not_a_duplicate(m):
    run_for(m.pipeline, "https://ghost.test/a-post", status=FeedItemRun.Status.FAILED)
    run_for(
        m.pipeline,
        "https://ghost.test/a-post",
        status=FeedItemRun.Status.HELD,
        item_key="guid-2",
    )
    c = cand(m, "a-post")
    apply_inspect(c, fetched(c.url), 1)
    assert c.state == State.INSPECTED


def test_when_excludes_and_a_when_edit_brings_it_back_on_refresh(m):
    m.pipeline.publish_when = {
        "join": "all",
        "conditions": [
            {"field": "rss-categories", "op": "contains", "value": "budget"},
        ],
    }
    m.pipeline.save()
    c = cand(m, "a-post")
    apply_inspect(c, fetched(c.url, tags=["Council"]), 1)
    assert c.excluded_reason == Reason.OUTSIDE_WHEN
    d = cand(m, "b-post")
    apply_inspect(d, fetched(d.url, tags=["Budget"]), 1)
    assert d.state == State.INSPECTED

    m.pipeline.publish_when = {
        "join": "all",
        "conditions": [
            {"field": "rss-categories", "op": "contains", "value": "council"},
        ],
    }
    m.pipeline.save()
    refresh_when(m)
    c.refresh_from_db()
    d.refresh_from_db()
    assert c.state == State.INSPECTED
    assert c.excluded_reason == ""
    assert d.state == State.EXCLUDED
    assert d.excluded_reason == Reason.OUTSIDE_WHEN


def test_refresh_when_leaves_other_exclusions_alone(m):
    c = cand(m, "paid")
    apply_inspect(c, fetched(c.url, access="paywalled"), 1)
    refresh_when(m)
    c.refresh_from_db()
    assert c.excluded_reason == Reason.PAYWALLED


def authors_map(entries):
    return {
        "version": 1,
        "sourceKind": "rss",
        "mappings": [
            {"sourceId": "rss-title", "propertyName": "title"},
            {
                "sourceId": "rss-creator",
                "propertyName": "authors",
                "resolve": "lookup",
                "lookup": {"entries": entries},
            },
        ],
    }


def test_held_name_follows_the_authors_entries_without_reinspect(m):
    m.pipeline.mapping_document = authors_map([])
    m.pipeline.save()
    c = cand(m, "a-post")
    apply_inspect(c, fetched(c.url, authors=["Ada Lovelace"]), 1)
    assert held_name(c, m) == "Ada Lovelace"

    m.pipeline.mapping_document = authors_map(
        [{"value": "ada lovelace", "refs": ["0xidentity-ada"]}],
    )
    m.pipeline.save()
    m.refresh_from_db()
    assert held_name(c, m) == ""

    m.pipeline.mapping_document = authors_map([])
    m.pipeline.save()
    m.unassigned_author = "name_only"
    m.save()
    assert held_name(c, m) == ""


def test_held_name_is_blank_without_a_pipeline(migration):
    c = cand(migration, "a")
    assert held_name(c, migration) == ""


def test_raw_item_reads_through_the_saved_map_like_a_feed_item(m):
    c = cand(m, "a-post")
    apply_inspect(
        c,
        fetched(c.url, authors=["Ada Lovelace", "Grace Hopper"], tags=["A", "B"]),
        1,
    )
    raw = candidate_raw_item(c)
    assert raw["guid"] == "https://ghost.test/a-post"
    # The address as discovered: a link-extract edge reads it (plan 3, call 5).
    assert raw["link"] == c.url
    assert source_value(raw, "rss-title") == "A post"
    assert source_value(raw, "rss-isoDate") == "2024-03-01T09:00:00+00:00"
    assert source_value(raw, "rss-pubDate") == "2024-03-01T09:00:00Z"
    assert source_value(raw, "rss-creator") == "Ada Lovelace, Grace Hopper"
    assert source_value(raw, "rss-dc:creator") == "Ada Lovelace, Grace Hopper"
    assert source_value(raw, "rss-enclosure-0") == "https://ghost.test/img/a.png"
    assert item_field_value(raw, "rss-categories") == "A, B"
    assert "content:encoded" not in raw


def site_with(candidates, **pages) -> FakeFetcher:
    f = FakeFetcher()
    for c in candidates:
        f.pages[c.url] = Page(page=page(title=c.canonical_url))
    f.pages.update(pages)
    return f


def test_the_task_inspects_in_batches_and_marks_ready_at_the_end(m):
    found = [cand(m, f"post-{i}") for i in range(30)]
    f = site_with(found)
    with (
        mock.patch.object(inspect_mod, "Fetcher", return_value=f),
        mock.patch.object(tasks.inspect_migration, "delay") as again,
    ):
        inspect_migration(m.pk)
        again.assert_called_once_with(m.pk)
    assert m.candidates.filter(state=State.FOUND).count() == 5  # noqa: PLR2004
    assert f.inspects == [c.url for c in found[:25]]
    m.refresh_from_db()
    assert m.status == Migration.Status.INSPECTING

    with (
        mock.patch.object(inspect_mod, "Fetcher", return_value=f),
        mock.patch.object(tasks.inspect_migration, "delay") as again,
    ):
        inspect_migration(m.pk)
        again.assert_not_called()
    m.refresh_from_db()
    assert m.status == Migration.Status.READY
    assert m.candidates.filter(state=State.INSPECTED).count() == 30  # noqa: PLR2004


def test_a_restarted_batch_reinspects_only_found_candidates(m):
    done = [cand(m, f"done-{i}") for i in range(3)]
    MigrationCandidate.objects.filter(pk__in=[c.pk for c in done]).update(
        state=State.INSPECTED,
    )
    left = [cand(m, f"left-{i}") for i in range(2)]
    f = site_with(done + left)
    with mock.patch.object(inspect_mod, "Fetcher", return_value=f):
        inspect_migration(m.pk)
    assert f.inspects == [c.url for c in left]
    m.refresh_from_db()
    assert m.status == Migration.Status.READY


def test_a_busy_host_counts_a_try_and_requeues_with_a_countdown(m):
    c = cand(m, "a")
    f = FakeFetcher(fail_on={c.url: HostBusyError("ghost.test", 30)})
    for tries in (1, 2):
        with (
            mock.patch.object(inspect_mod, "Fetcher", return_value=f),
            mock.patch.object(tasks.inspect_migration, "apply_async") as later,
        ):
            inspect_migration(m.pk)
        c.refresh_from_db()
        assert c.state == State.FOUND
        assert c.inspect_tries == tries
        assert later.call_args.kwargs["countdown"] >= 30  # noqa: PLR2004
    with mock.patch.object(inspect_mod, "Fetcher", return_value=f):
        inspect_migration(m.pk)
    c.refresh_from_db()
    assert c.state == State.EXCLUDED
    assert c.excluded_reason == Reason.UNREADABLE
    m.refresh_from_db()
    assert m.status == Migration.Status.READY


def test_a_refused_url_is_unreadable(m):
    from permapress_api.auto_publish.ingest_client import FetchRefusedError  # noqa: PLC0415

    c = cand(m, "a")
    f = FakeFetcher(fail_on={c.url: FetchRefusedError("URL host is not allowed")})
    with mock.patch.object(inspect_mod, "Fetcher", return_value=f):
        inspect_migration(m.pk)
    c.refresh_from_db()
    assert c.excluded_reason == Reason.UNREADABLE
    assert "URL host is not allowed" in c.inspect_error


def test_an_error_on_a_candidate_counts_a_try_then_gives_up(m):
    c = cand(m, "a")
    f = FakeFetcher(fail_on={c.url: RuntimeError("feed-ingest is down")})
    for tries in (1, 2):
        with (
            mock.patch.object(inspect_mod, "Fetcher", return_value=f),
            mock.patch.object(tasks.inspect_migration, "apply_async") as later,
        ):
            inspect_migration(m.pk)
        c.refresh_from_db()
        assert c.state == State.FOUND
        assert c.inspect_tries == tries
        assert later.call_args.kwargs["countdown"] >= 60  # noqa: PLR2004
    with mock.patch.object(inspect_mod, "Fetcher", return_value=f):
        inspect_migration(m.pk)
    c.refresh_from_db()
    assert c.excluded_reason == Reason.UNREADABLE
    assert "Couldn't read this page" in c.inspect_error


def test_a_soft_time_limit_counts_a_try_for_the_candidate_in_flight(m):
    from celery.exceptions import SoftTimeLimitExceeded  # noqa: PLC0415

    c = cand(m, "slow")
    f = FakeFetcher(fail_on={c.url: SoftTimeLimitExceeded()})
    with (
        mock.patch.object(inspect_mod, "Fetcher", return_value=f),
        mock.patch.object(tasks.inspect_migration, "delay") as again,
    ):
        inspect_migration(m.pk)
    again.assert_called_once_with(m.pk)
    c.refresh_from_db()
    assert c.inspect_tries == 1


def test_a_page_that_moved_off_the_site_is_unreadable(m):
    c = cand(m, "go/xyz")
    apply_inspect(
        c,
        fetched(c.url, final_url="https://other-publisher.test/story/"),
        10,
    )
    assert c.state == State.EXCLUDED
    assert c.excluded_reason == Reason.UNREADABLE
    assert c.inspect_error == "This page moved to other-publisher.test."


def test_a_page_canonical_too_long_to_store_keeps_the_candidates(m):
    c = cand(m, "a")
    apply_inspect(
        c,
        fetched(c.url, canonicalUrl="https://ghost.test/" + "b" * 2100),
        10,
    )
    c.refresh_from_db()
    assert c.canonical_url == "https://ghost.test/a"
    assert c.state == State.INSPECTED


def test_the_migration_tasks_are_acked_late():
    for task in (
        tasks.check_migration_link,
        tasks.discover_migration,
        tasks.inspect_migration,
    ):
        assert task.acks_late
        assert task.reject_on_worker_lost
