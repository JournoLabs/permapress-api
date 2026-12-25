"""Reading a Re-publish post's page at its turn, through the host's turn."""

from __future__ import annotations

import json
from unittest import mock

import httpx
import pytest
from django.core.cache import cache

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.models import MigrationCandidate
from permapress_api.auto_publish.site_migration.extract import ExtractFailedError
from permapress_api.auto_publish.site_migration.extract import extract_candidate
from permapress_api.auto_publish.site_migration.extract import migration_raw_item
from permapress_api.auto_publish.site_migration.inspect import candidate_raw_item
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.auto_publish.tests.test_site_migration_fetching import FakeClock
from permapress_api.auto_publish.tests.test_site_migration_fetching import Site
from permapress_api.auto_publish.tests.test_site_migration_fetching import make_fetcher

pytestmark = pytest.mark.django_db

State = MigrationCandidate.State
Reason = MigrationCandidate.Reason


def body(html: str = "<p>The post.</p>", **kw) -> dict:
    return {"html": html, "title": "Post 1", **kw}


def first(m) -> MigrationCandidate:
    return m.candidates.get(canonical_url="https://ghost.test/post-1")


def test_extract_reads_the_candidates_url_not_the_canonical(ready_migration):
    c = first(ready_migration)
    fetcher = FakeFetcher(
        pages={"https://ghost.test/post-1/": Page(page=body())},
    )
    page, answered, elapsed = extract_candidate(c, fetcher)
    assert page["html"] == "<p>The post.</p>"
    assert answered == "https://ghost.test/post-1/"
    assert elapsed >= 0
    assert fetcher.extracts == ["https://ghost.test/post-1/"]


def test_a_refused_address_is_a_failed_extract(ready_migration):
    c = first(ready_migration)
    refused = ingest_client.FetchRefusedError("URL host is not allowed")
    with pytest.raises(ExtractFailedError) as caught:
        extract_candidate(c, FakeFetcher(fail_on={c.url: refused}))
    assert caught.value.sentence == (
        "Couldn't read this page on ghost.test: URL host is not allowed"
    )


def test_a_transport_error_is_not_a_failed_extract(ready_migration):
    c = first(ready_migration)
    with pytest.raises(httpx.ConnectError):
        extract_candidate(c, FakeFetcher(fail_on={c.url: httpx.ConnectError("down")}))


def test_a_404_falls_back_to_a_duplicates_url(ready_migration):
    c = first(ready_migration)
    MigrationCandidate.objects.create(
        migration=ready_migration,
        url="https://ghost.test/2021/post-1",
        canonical_url="https://ghost.test/2021/post-1",
        state=State.EXCLUDED,
        excluded_reason=Reason.DUPLICATE,
        duplicate_of_candidate=c,
    )
    fetcher = FakeFetcher(
        pages={"https://ghost.test/2021/post-1": Page(page=body("<p>Old.</p>"))},
    )
    page, answered, _ = extract_candidate(c, fetcher)
    assert page["html"] == "<p>Old.</p>"
    assert answered == "https://ghost.test/2021/post-1"
    assert fetcher.extracts == [
        "https://ghost.test/post-1/",
        "https://ghost.test/2021/post-1",
    ]


def test_a_404_with_no_duplicate_raises_naming_the_site(ready_migration):
    with pytest.raises(ExtractFailedError) as caught:
        extract_candidate(first(ready_migration), FakeFetcher())
    assert caught.value.status == 404  # noqa: PLR2004
    assert caught.value.sentence == "The page is gone from ghost.test (404)."


def test_a_server_error_does_not_try_duplicates(ready_migration):
    c = first(ready_migration)
    fetcher = FakeFetcher(pages={"https://ghost.test/post-1/": Page(status=500)})
    with pytest.raises(ExtractFailedError) as caught:
        extract_candidate(c, fetcher)
    assert caught.value.sentence == "ghost.test didn't answer (500)."


def test_an_empty_body_raises(ready_migration):
    fetcher = FakeFetcher(pages={"https://ghost.test/post-1/": Page(page=body(""))})
    with pytest.raises(ExtractFailedError) as caught:
        extract_candidate(first(ready_migration), fetcher)
    assert caught.value.sentence == (
        "PermaPress couldn't find the post's text on ghost.test."
    )


def test_robots_disallowed_is_status_0(ready_migration):
    fetcher = FakeFetcher(
        pages={"https://ghost.test/post-1/": Page(page=body())},
        robots={"ghost.test": "User-agent: PermaPressArchive\nDisallow: /\n"},
    )
    with pytest.raises(ExtractFailedError) as caught:
        extract_candidate(first(ready_migration), fetcher)
    assert caught.value.status == 0
    assert "robots.txt" in caught.value.sentence
    assert fetcher.extracts == []


@pytest.fixture
def site(monkeypatch):
    clock = FakeClock()
    s = Site(clock)
    monkeypatch.setattr(ingest_client, "fetch_text", s.fetch_text)
    monkeypatch.setattr(ingest_client, "inspect_page", s.inspect_page)
    cache.clear()
    yield s
    cache.clear()


def test_www_and_bare_host_share_one_turn(settings, site):
    settings.MIGRATION_HOST_DELAY_MS = 1000
    clock = site.clock
    f = make_fetcher(clock)
    f.get("https://www.ghost.test/robots.txt")
    f.get("https://ghost.test/robots.txt")
    start = clock.now
    f.get("https://www.ghost.test/a")
    f.get("https://ghost.test/b")
    a, b = site.page_starts()
    assert b - a >= 1.0
    assert a >= start


def test_fetcher_extract_goes_through_the_host_turn(settings, site, monkeypatch):
    settings.MIGRATION_HOST_DELAY_MS = 1000
    calls = []

    def extract_for_archive(url, timeout=None):
        site.starts.append((url, site.clock.now))
        calls.append(url)
        return {"status": 200, "finalUrl": url, "page": body()}

    monkeypatch.setattr(ingest_client, "extract_for_archive", extract_for_archive)
    f = make_fetcher(site.clock)
    got = f.extract("https://ghost.test/post-1/")
    assert got.ok
    assert got.page == body()
    f.extract("https://ghost.test/post-2/")
    a, b = site.page_starts()
    assert b - a >= 1.0


def ingest(status: int, payload: dict, seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(status, json=payload)

    real = httpx.Client
    return mock.patch(
        "permapress_api.auto_publish.ingest_client.httpx.Client",
        lambda **kw: real(transport=httpx.MockTransport(handler), **kw),
    )


def test_extract_for_archive_asks_for_the_archive_read():
    seen: list[dict] = []
    page = {"html": "<p>x</p>", "finalUrl": "https://ghost.test/p/"}
    with ingest(200, page, seen):
        got = ingest_client.extract_for_archive("https://ghost.test/p")
    assert seen == [
        {"url": "https://ghost.test/p", "archive": True, "allowEmpty": True},
    ]
    assert got == {"status": 200, "finalUrl": "https://ghost.test/p/", "page": page}


def test_extract_for_archive_reports_the_upstream_status():
    seen: list[dict] = []
    failed = {
        "error": "Upstream fetch failed (429)",
        "upstreamStatus": 429,
        "finalUrl": "https://ghost.test/p/",
        "retryAfter": "9",
    }
    with ingest(502, failed, seen):
        got = ingest_client.extract_for_archive("https://ghost.test/p")
    assert got == {
        "status": 429,
        "finalUrl": "https://ghost.test/p/",
        "retryAfter": "9",
        "page": None,
    }
    with (
        ingest(400, {"error": "URL host is not allowed"}, seen),
        pytest.raises(ingest_client.FetchRefusedError),
    ):
        ingest_client.extract_for_archive("https://10.0.0.1/p")


def test_raw_item_link_is_the_url_and_guid_the_canonical(ready_migration):
    c = first(ready_migration)
    raw = candidate_raw_item(c)
    assert raw["link"] == "https://ghost.test/post-1/"
    assert raw["guid"] == "https://ghost.test/post-1"


def test_migration_raw_item_fills_content_and_prefetches(ready_migration):
    c = first(ready_migration)
    fetcher = FakeFetcher(
        pages={
            "https://ghost.test/post-1/": Page(
                page=body(finalUrl="https://ghost.test/post-1/amp/"),
            ),
        },
    )
    raw, prefetched = migration_raw_item(c, fetcher)
    assert raw["content:encoded"] == "<p>The post.</p>"
    assert raw["link"] == "https://ghost.test/post-1/"
    assert set(prefetched) == {
        "https://ghost.test/post-1/",
        "https://ghost.test/post-1/amp/",
    }
    c.refresh_from_db()
    assert c.extracted_ms is not None
