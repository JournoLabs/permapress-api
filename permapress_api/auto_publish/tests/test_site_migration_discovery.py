from __future__ import annotations

import json
import math
from unittest import mock

import pytest

from permapress_api.auto_publish.ingest_client import NOT_A_FEED
from permapress_api.auto_publish.ingest_client import NotAFeedError
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration import discovery
from permapress_api.auto_publish.site_migration.discovery import add_candidates
from permapress_api.auto_publish.site_migration.discovery import detect_platform
from permapress_api.auto_publish.site_migration.discovery import initial_cursor
from permapress_api.auto_publish.site_migration.discovery import run_discovery
from permapress_api.auto_publish.site_migration.urls import canonicalize
from permapress_api.auto_publish.tasks import discover_migration
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.conftest import load_site
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page

PROFILES = ["ghost", "substack", "wordpress", "plain"]

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("feed_parser")]


def make_migration(base: str, **kw) -> Migration:
    return Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        source_url=base,
        scope=base.rstrip("/") + "/",
        status=Migration.Status.DISCOVERING,
        **kw,
    )


def discover(migration: Migration, fetcher, extra=None) -> Migration:
    migration.discovery_cursor = initial_cursor(extra)
    migration.save()
    for _ in range(50):
        if run_discovery(migration, fetcher, math.inf):
            break
    else:
        pytest.fail("discovery never finished")
    migration.refresh_from_db()
    return migration


def canonicals(migration: Migration, **filters) -> set[str]:
    return set(
        MigrationCandidate.objects.filter(migration=migration, **filters).values_list(
            "canonical_url",
            flat=True,
        ),
    )


def log_of(migration: Migration) -> dict[str, dict]:
    return {entry["source"]: entry for entry in migration.discovery_log}


def wanted(dump: dict, scope: str, **filters) -> set[str]:
    return {
        canonicalize(p["canonicalUrl"], scope)
        for p in dump["truth"]["posts"]
        if p["kind"] == "post" and all(p[k] == v for k, v in filters.items())
    }


@pytest.mark.parametrize("profile", PROFILES)
def test_discovery_finds_every_post_in_truth(profile):
    dump = load_site(profile)
    m = discover(make_migration(dump["base"]), FakeFetcher.from_dump(dump))
    assert wanted(dump, m.scope) <= canonicals(m)
    assert m.discovery_cursor is None


@pytest.mark.parametrize("profile", PROFILES)
def test_nothing_outside_the_scope_or_listing_like_is_kept(profile):
    dump = load_site(profile)
    m = discover(make_migration(dump["base"]), FakeFetcher.from_dump(dump))
    for url in canonicals(m):
        assert url.startswith(m.scope)
        assert url != m.scope
        assert "/page/" not in url
        assert not url.endswith((".xml", ".txt", "/about", "/feed", "/rss"))


def test_detect_platform():
    assert detect_platform('<meta name="generator" content="Ghost 5.96">') == "ghost"
    assert detect_platform('<link href="https://substackcdn.com/x.css">') == "substack"
    assert (
        detect_platform('<meta name="generator" content="WordPress 6.7">')
        == "wordpress"
    )
    assert detect_platform('<img src="/wp-content/uploads/a.png">') == "wordpress"
    assert detect_platform("<p>hello</p>") == ""


def test_ghost_uses_its_sitemap_and_skips_tag_and_author_sitemaps(site_dump):
    base = site_dump["base"]
    f = FakeFetcher.from_dump(site_dump)
    f.pages[f"{base}/sitemap.xml"] = Page(
        '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(
            f"<sitemap><loc>{base}/{name}</loc></sitemap>"
            for name in (
                "sitemap-posts.xml",
                "sitemap-pages.xml",
                "sitemap-tags.xml",
                "sitemap-authors.xml",
            )
        )
        + "</sitemapindex>",
        content_type="application/xml",
    )
    m = discover(make_migration(base), f)
    assert m.platform == Migration.Platform.GHOST
    assert f"{base}/sitemap-posts.xml" in f.gets
    for skipped in ("sitemap-pages.xml", "sitemap-tags.xml", "sitemap-authors.xml"):
        assert f"{base}/{skipped}" not in f.gets
    assert f.gets.count(f"{base}/sitemap-posts.xml") == 1
    in_sitemap = wanted(site_dump, m.scope, inSitemap=True)
    assert in_sitemap <= canonicals(m, discovered_by="sitemap")


@pytest.mark.parametrize("site_dump", ["substack"], indirect=True)
def test_substack_pages_the_archive_until_empty(site_dump):
    base = site_dump["base"]
    f = FakeFetcher.from_dump(site_dump)
    m = discover(make_migration(base), f)
    assert m.platform == Migration.Platform.SUBSTACK
    want = wanted(site_dump, m.scope, inSitemap=True)
    archive = [u for u in f.gets if "/api/v1/archive" in u]
    # One page of every post in the archive, then the empty page that ends it.
    assert archive == [
        f"{base}/api/v1/archive?sort=new&offset=0&limit=50",
        f"{base}/api/v1/archive?sort=new&offset={len(want)}&limit=50",
    ]
    assert want <= canonicals(m, discovered_by="substack-archive")


@pytest.mark.parametrize("site_dump", ["wordpress"], indirect=True)
def test_wordpress_reads_the_post_sitemaps_and_feed_pages(site_dump):
    base = site_dump["base"]
    f = FakeFetcher.from_dump(site_dump)
    m = discover(make_migration(base), f)
    assert m.platform == Migration.Platform.WORDPRESS
    assert f"{base}/wp-sitemap-posts-post-1.xml" in f.gets
    assert f"{base}/feed/?paged=2" in f.gets
    assert f"{base}/feed/?paged=3" in f.gets
    assert log_of(m)["feed-page"]["found"] > 0


@pytest.mark.parametrize("site_dump", ["plain"], indirect=True)
def test_plain_is_found_by_crawl_alone(site_dump):
    m = discover(make_migration(site_dump["base"]), FakeFetcher.from_dump(site_dump))
    log = log_of(m)
    assert m.platform == Migration.Platform.NONE
    assert log["sitemap"]["found"] == 0
    assert log["crawl"]["found"] > 0
    assert wanted(site_dump, m.scope) <= canonicals(m)


@pytest.mark.parametrize("profile", ["ghost", "substack", "wordpress"])
def test_posts_missing_from_the_sitemap_are_found_by_another_source(profile):
    dump = load_site(profile)
    m = discover(make_migration(dump["base"]), FakeFetcher.from_dump(dump))
    missing = wanted(dump, m.scope, inSitemap=False)
    assert missing
    found = canonicals(m)
    assert missing <= found
    assert not missing & canonicals(m, discovered_by="sitemap")


def test_out_of_scope_urls_in_a_sitemap_are_never_kept_or_fetched():
    base = "https://example.test"
    urlset = (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<url><loc>https://blog.example.test/a</loc></url>"
        "<url><loc>https://cdn.example.net/b</loc></url>"
        f"<url><loc>{base}/c</loc></url>"
        "</urlset>"
    )
    index = (
        '<?xml version="1.0"?><sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        "<sitemap><loc>https://cdn.example.net/more.xml</loc></sitemap>"
        f"<sitemap><loc>{base}/posts.xml</loc></sitemap>"
        "</sitemapindex>"
    )
    f = FakeFetcher(
        pages={
            f"{base}/": "<html><body><p>Home</p></body></html>",
            f"{base}/robots.txt": Page(
                "Sitemap: https://cdn.example.net/sitemap.xml\n",
                content_type="text/plain",
            ),
            f"{base}/sitemap.xml": Page(index, content_type="application/xml"),
            f"{base}/posts.xml": Page(urlset, content_type="application/xml"),
        },
    )
    m = discover(make_migration(base), f)
    assert canonicals(m) == {f"{base}/c"}
    assert not [u for u in f.gets if "cdn.example.net" in u or "blog." in u]


def test_a_sitemap_with_a_doctype_is_refused():
    base = "https://example.test"
    evil = (
        '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "x">]>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{base}/c</loc></url></urlset>"
    )
    f = FakeFetcher(
        pages={
            f"{base}/": "<html></html>",
            f"{base}/sitemap.xml": Page(evil, content_type="application/xml"),
        },
    )
    m = discover(make_migration(base), f)
    assert canonicals(m) == set()
    assert log_of(m)["sitemap"]["error"]


def test_robots_disallowed_urls_are_never_kept():
    base = "https://example.test"
    urlset = (
        '<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        f"<url><loc>{base}/private/a</loc></url><url><loc>{base}/b</loc></url></urlset>"
    )
    f = FakeFetcher(
        pages={
            f"{base}/": f'<html><body><a href="{base}/private/c">c</a></body></html>',
            f"{base}/sitemap.xml": Page(urlset, content_type="application/xml"),
        },
        robots={"example.test": "User-agent: *\nDisallow: /private/\n"},
    )
    m = discover(make_migration(base), f)
    assert canonicals(m) == {f"{base}/b"}


def test_a_listing_or_archive_robots_disallows_is_logged_as_that():
    base = "https://example.test"
    f = FakeFetcher(
        pages={f"{base}/": '<script src="https://substackcdn.com/x.js"></script>'},
        robots={"example.test": "User-agent: *\nDisallow: /api/\nDisallow: /list/\n"},
    )
    m = discover(make_migration(base), f)
    refused = "example.test's robots.txt doesn't let PermaPress read"
    archive = f"{base}/api/v1/archive?sort=new&offset=0&limit=50"
    assert log_of(m)["substack-archive"]["error"] == f"{refused} {archive}."
    m = discover(m, f, extra={"listing": [f"{base}/list/"]})
    assert log_of(m)["listing"]["error"] == f"{refused} {base}/list/."
    m = discover(m, f, extra={"listing": [f"{base}/gone/"]})
    assert log_of(m)["listing"]["error"] == f"{base}/gone/ answered 404"


def test_discovery_stops_at_max_candidates_and_logs_it(settings, site_dump):
    settings.MIGRATION_MAX_CANDIDATES = 5
    m = discover(make_migration(site_dump["base"]), FakeFetcher.from_dump(site_dump))
    assert m.candidates.count() == 5  # noqa: PLR2004
    assert any(entry.get("capped") for entry in m.discovery_log)


def test_add_candidates_canonicalises_and_counts_only_new(migration):
    added = add_candidates(
        migration,
        [
            "https://ghost.test/a/",
            "http://ghost.test/a?utm_source=x",
            "https://elsewhere.test/b",
            "https://ghost.test/b",
        ],
        "pasted",
    )
    assert added == 2  # noqa: PLR2004
    assert add_candidates(migration, ["https://ghost.test/b/"], "pasted") == 0
    first = migration.candidates.get(canonical_url="https://ghost.test/a")
    assert first.url == "https://ghost.test/a/"
    assert first.discovered_by == "pasted"
    log = log_of(migration)["pasted"]
    assert log["found"] == 5  # noqa: PLR2004
    assert log["added"] == 2  # noqa: PLR2004


def test_a_resumed_discovery_adds_no_duplicates(site_dump):
    whole = discover(
        make_migration(site_dump["base"]),
        FakeFetcher.from_dump(site_dump),
    )
    expected = {u.replace(whole.scope, "") for u in canonicals(whole)}
    whole.delete()

    m = make_migration(site_dump["base"])
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher.from_dump(site_dump)
    runs = 0
    while True:
        runs += 1
        # Each run reads three pages, then its deadline has passed.
        done = run_discovery(m, f, 3, clock=iter(range(10_000)).__next__)
        m = Migration.objects.get(pk=m.pk)
        if done:
            break
        assert m.discovery_cursor is not None
    assert runs > 3  # noqa: PLR2004
    assert {u.replace(m.scope, "") for u in canonicals(m)} == expected


def test_extra_sources_refuse_nothing_in_scope_and_rerun_only_themselves(site_dump):
    base = site_dump["base"]
    m = discover(make_migration(base), FakeFetcher.from_dump(site_dump))
    before = m.candidates.count()
    f = FakeFetcher.from_dump(site_dump)
    f.pages[f"{base}/reading-list/"] = (
        f'<html><body><a href="{base}/an-old-one/">x</a>'
        '<a href="https://elsewhere.test/x">y</a></body></html>'
    )
    m = discover(
        m,
        f,
        extra={"listing": [f"{base}/reading-list/"], "pasted": [f"{base}/thing.html"]},
    )
    assert f.gets == [f"{base}/reading-list/"]
    assert canonicals(m, discovered_by="listing") == {f"{base}/an-old-one"}
    assert canonicals(m, discovered_by="pasted") == {f"{base}/thing.html"}
    assert m.candidates.count() == before + 2


def test_no_pipeline_gets_one_made_off_with_the_feed_found(site_dump):
    base = site_dump["base"]
    m = discover(make_migration(base), FakeFetcher.from_dump(site_dump))
    assert m.pipeline is not None
    pipeline = FeedPipeline.objects.get(pk=m.pipeline_id)
    assert pipeline.feed_url == f"{base}/rss/"
    assert pipeline.enabled is False
    assert pipeline.wallet_address == MIGRATION_WALLET
    assert pipeline.publication_seed_uid == MIGRATION_PUBLICATION
    assert log_of(m)["feed-page"]["feed"] == f"{base}/rss/"


def test_a_site_without_a_feed_leaves_the_pipeline_null():
    base = "https://example.test"
    f = FakeFetcher(
        pages={f"{base}/": '<html><body><a href="/a-post">a</a></body></html>'},
    )
    m = discover(make_migration(base), f)
    assert m.pipeline is None
    assert canonicals(m) == {f"{base}/a-post"}


def test_a_given_pipelines_feed_is_read(site_dump, migration):
    base = site_dump["base"]
    pipeline = FeedPipeline.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        feed_url=f"{base}/rss/?format=x",
    )
    f = FakeFetcher.from_dump(site_dump)
    f.pages[f"{base}/rss/?format=x"] = f.pages[f"{base}/rss/"]
    m = discover(make_migration(base, pipeline=pipeline), f)
    assert f"{base}/rss/?format=x" in f.gets
    assert f"{base}/rss/" not in f.gets
    assert m.pipeline_id == pipeline.pk


def test_a_feed_address_that_is_not_a_feed_is_logged_as_that(site_dump, feed_parser):
    feed_parser.side_effect = NotAFeedError()
    base = site_dump["base"]
    m = discover(make_migration(base), FakeFetcher.from_dump(site_dump))
    error = log_of(m)["feed-page"]["error"]
    assert error.endswith(f": {NOT_A_FEED}")


def test_an_unreadable_home_page_fails_the_migration_with_the_reason():
    base = "https://example.test"
    m = make_migration(base)
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher(pages={f"{base}/": Page(status=503)})
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.delay",
        ) as inspect,
    ):
        discover_migration(m.pk)
    m.refresh_from_db()
    assert m.status == Migration.Status.FAILED
    assert m.failure == "Couldn't read example.test: the site answered 503."
    inspect.assert_not_called()


def test_the_crawl_follows_pagination_past_its_depth():
    base = "https://deep.test"
    pages: dict = {}
    last = 8
    for n in range(1, last + 1):
        here = f"{base}/" if n == 1 else f"{base}/page/{n}/"
        more = f'<a href="{base}/page/{n + 1}/">Older</a>' if n < last else ""
        pages[here] = (
            f'<html><body><a href="{base}/post-{n}/">Post {n}</a>{more}</body></html>'
        )
    m = make_migration(base)
    m.discovery_cursor = {"pending": [{"source": "crawl"}], "current": None}
    m.save()
    for _ in range(100):
        if run_discovery(m, FakeFetcher(pages=pages), math.inf):
            break
    assert canonicals(m) == {f"{base}/post-{n}" for n in range(1, last + 1)}


def test_sources_added_while_discovery_runs_are_read_not_lost(site_dump):
    base = site_dump["base"]
    m = make_migration(base)
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher.from_dump(site_dump)
    f.pages[f"{base}/reading-list/"] = (
        f'<html><body><a href="{base}/an-old-one/">x</a></body></html>'
    )
    # The task's own copy of the migration is read before the author adds sources.
    running = Migration.objects.get(pk=m.pk)
    with mock.patch(
        "permapress_api.auto_publish.tasks.discover_migration.delay",
    ) as delay:
        discovery.add_sources(m, {"listing": [f"{base}/reading-list/"]})
    delay.assert_not_called()
    for _ in range(50):
        if run_discovery(running, f, math.inf):
            break
    running.refresh_from_db()
    assert running.discovery_cursor is None
    assert canonicals(running, discovered_by="listing") == {f"{base}/an-old-one"}


def test_add_sources_starts_discovery_when_it_is_idle(
    migration,
    django_capture_on_commit_callbacks,
):
    migration.status = Migration.Status.READY
    migration.save()
    with (
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.delay",
        ) as delay,
        django_capture_on_commit_callbacks(execute=True),
    ):
        discovery.add_sources(migration, {"pasted": ["https://ghost.test/b"]})
    delay.assert_called_once_with(migration.pk)
    migration.refresh_from_db()
    assert migration.status == Migration.Status.DISCOVERING
    assert migration.discovery_cursor["pending"] == [
        {"source": "pasted", "urls": ["https://ghost.test/b"]},
    ]


def test_a_finished_discovery_does_not_overwrite_a_restarted_one(site_dump):
    m = make_migration(site_dump["base"])
    m.discovery_cursor = {"pending": [], "current": None}
    m.save()
    f = FakeFetcher.from_dump(site_dump)

    real_run = discovery.run_discovery

    def run_then_restart(*args, **kwargs):
        done = real_run(*args, **kwargs)
        # The author adds sources after the cursor is cleared, before the status.
        Migration.objects.filter(pk=m.pk).update(
            discovery_cursor=initial_cursor({"pasted": ["https://x"]}),
        )
        return done

    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(discovery, "run_discovery", run_then_restart),
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.delay",
        ) as inspect,
    ):
        discover_migration(m.pk)
    m.refresh_from_db()
    assert m.status == Migration.Status.DISCOVERING
    inspect.assert_not_called()


def test_the_task_requeues_until_done_then_starts_inspect(site_dump):
    m = make_migration(site_dump["base"])
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher.from_dump(site_dump)
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch.object(discovery, "TASK_DEADLINE_S", 0),
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.delay",
        ) as again,
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.delay",
        ) as inspect,
    ):
        discover_migration(m.pk)
        again.assert_called_once_with(m.pk)
        inspect.assert_not_called()
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.tasks.inspect_migration.delay",
        ) as inspect,
    ):
        discover_migration(m.pk)
    m.refresh_from_db()
    assert m.status == Migration.Status.INSPECTING
    inspect.assert_called_once_with(m.pk)


def test_a_busy_host_requeues_with_a_countdown(site_dump):
    from permapress_api.auto_publish.site_migration.fetching import HostBusyError  # noqa: PLC0415

    m = make_migration(site_dump["base"])
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher.from_dump(site_dump)
    f.fail_on[f"{site_dump['base']}/"] = HostBusyError("ghost.test", 42)
    with (
        mock.patch.object(discovery, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.apply_async",
        ) as later,
    ):
        discover_migration(m.pk)
    later.assert_called_once()
    assert later.call_args.kwargs["countdown"] >= 42  # noqa: PLR2004
    m.refresh_from_db()
    assert m.status == Migration.Status.DISCOVERING
    assert m.discovery_cursor == {**initial_cursor(), "stalls": 1}


def test_a_url_too_long_to_store_is_skipped(migration):
    long_url = "https://ghost.test/" + "a" * 2100
    assert (
        add_candidates(migration, [long_url, "https://ghost.test/ok/"], "sitemap") == 1
    )
    assert canonicals(migration) == {"https://ghost.test/ok"}


def _run_with(m, fetcher, run=None):
    patches = [
        mock.patch.object(discovery, "Fetcher", return_value=fetcher),
        mock.patch("permapress_api.auto_publish.tasks.discover_migration.delay"),
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.apply_async",
        ),
        mock.patch("permapress_api.auto_publish.tasks.inspect_migration.delay"),
    ]
    if run is not None:
        patches.append(mock.patch.object(discovery, "run_discovery", run))
    with patches[0], patches[1] as delay, patches[2] as later, patches[3]:
        if run is not None:
            with patches[4]:
                discover_migration(m.pk)
        else:
            discover_migration(m.pk)
    return delay, later


def test_an_unexpected_error_requeues_later_then_gives_up(site_dump):
    m = make_migration(site_dump["base"])
    m.discovery_cursor = initial_cursor()
    m.save()

    def boom(*args, **kwargs):
        msg = "feed-ingest is down"
        raise RuntimeError(msg)

    for _ in range(discovery.MAX_STALLS - 1):
        _, later = _run_with(m, FakeFetcher.from_dump(site_dump), boom)
        assert later.call_args.kwargs["countdown"] >= 60  # noqa: PLR2004
        m.refresh_from_db()
        assert m.status == Migration.Status.DISCOVERING
    _, later = _run_with(m, FakeFetcher.from_dump(site_dump), boom)
    later.assert_not_called()
    m.refresh_from_db()
    assert m.status == Migration.Status.FAILED
    assert "Discovery kept stopping" in m.failure


def test_a_host_busy_every_time_gives_up(site_dump):
    from permapress_api.auto_publish.site_migration.fetching import HostBusyError  # noqa: PLC0415

    m = make_migration(site_dump["base"])
    m.discovery_cursor = initial_cursor()
    m.save()
    f = FakeFetcher(fail_on={f"{site_dump['base']}/": HostBusyError("x", 60)})
    for _ in range(discovery.MAX_STALLS):
        _run_with(m, f)
    m.refresh_from_db()
    assert m.status == Migration.Status.FAILED


def test_progress_resets_the_stall_count(site_dump):
    m = make_migration(site_dump["base"])
    m.discovery_cursor = {**initial_cursor(), "stalls": discovery.MAX_STALLS - 1}
    m.save()
    with mock.patch.object(discovery, "TASK_DEADLINE_S", 0):
        _run_with(m, FakeFetcher.from_dump(site_dump))
    m.refresh_from_db()
    assert m.status == Migration.Status.DISCOVERING
    assert not m.discovery_cursor.get("stalls")


def test_substack_paging_stops_when_a_page_adds_nothing():
    base = "https://loop.test"
    m = make_migration(base)
    rows = json.dumps([{"canonical_url": f"{base}/p/same"}])
    f = FakeFetcher()
    f.pages[f"{base}/"] = (
        '<html><head><script src="https://substackcdn.com/x.js"></script></head></html>'
    )
    for offset in range(200):
        f.pages[f"{base}/api/v1/archive?sort=new&offset={offset}&limit=50"] = Page(
            body=rows,
            content_type="application/json",
        )
    m.discovery_cursor = {"pending": [{"source": "platform"}], "current": None}
    m.save()
    for _ in range(20):
        if run_discovery(m, f, math.inf):
            break
    archive_reads = [u for u in f.gets if "/api/v1/archive" in u]
    assert len(archive_reads) == 2  # noqa: PLR2004
