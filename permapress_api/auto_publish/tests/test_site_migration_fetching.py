from __future__ import annotations

import re
from pathlib import Path
from unittest import mock

import httpx
import pytest
from django.core.cache import cache

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.site_migration import fetching
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import HostBusyError

ROBOTS = "https://ghost.test/robots.txt"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000_000.0
        self.on_sleep = None

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(seconds, 0)
        if self.on_sleep:
            self.on_sleep()


@pytest.fixture
def fake_clock():
    return FakeClock()


@pytest.fixture(autouse=True)
def _clear_cache():
    cache.clear()
    yield
    cache.clear()


def answer(
    status=200,
    body="",
    retry_after=None,
    url=None,
    content_type="text/html",
):
    return {
        "status": status,
        "finalUrl": url,
        "contentType": content_type,
        "retryAfter": retry_after,
        "body": body,
    }


class Site:
    """Stands in for feed-ingest /fetch-text and /inspect; records each URL's start."""

    def __init__(self, clock: FakeClock, robots: dict | None = None) -> None:
        self.clock = clock
        self.robots = robots or answer(404, content_type="text/plain")
        self.queue: dict[str, list[dict]] = {}
        self.starts: list[tuple[str, float]] = []

    def fetch_text(self, url, accept=None):
        if url.endswith("/robots.txt"):
            return {**self.robots, "finalUrl": url}
        return self._next(url)

    def inspect_page(self, url):
        got = self._next(url)
        return {
            "status": got["status"],
            "finalUrl": got["finalUrl"],
            "retryAfter": got["retryAfter"],
            "page": {"title": "t"} if 200 <= got["status"] < 300 else None,  # noqa: PLR2004
        }

    def _next(self, url):
        self.starts.append((url, self.clock.now))
        answers = self.queue.get(url) or [answer()]
        got = answers.pop(0) if len(answers) > 1 else answers[0]
        return {**got, "finalUrl": got["finalUrl"] or url}

    def page_starts(self):
        return [t for u, t in self.starts]


@pytest.fixture
def site(fake_clock, monkeypatch):
    s = Site(fake_clock)
    monkeypatch.setattr(ingest_client, "fetch_text", s.fetch_text)
    monkeypatch.setattr(ingest_client, "inspect_page", s.inspect_page)
    return s


def make_fetcher(clock: FakeClock, **kw) -> Fetcher:
    return Fetcher(clock=clock, sleep=clock.sleep, **kw)


def test_requests_to_one_host_are_spaced_by_the_delay(settings, fake_clock, site):
    settings.MIGRATION_HOST_DELAY_MS = 1000
    f = make_fetcher(fake_clock)
    start = fake_clock.now
    for path in ("a", "b", "c"):
        assert f.get(f"https://ghost.test/{path}").status == 200  # noqa: PLR2004
    # robots.txt took the first turn
    assert [t - start for t in site.page_starts()] == [1.0, 2.0, 3.0]


def test_other_hosts_are_not_held_up(settings, fake_clock, site):
    settings.MIGRATION_HOST_DELAY_MS = 1000
    f = make_fetcher(fake_clock)
    f.get("https://ghost.test/a")
    cache.set("migration:host:ghost.test:next", fake_clock.now + 100)
    before = fake_clock.now
    f.get("https://other.test/a")
    # other.test waits for its own robots.txt only, not for ghost.test's next turn
    assert site.page_starts()[-1] == before + 1.0


def test_retry_after_is_honoured_then_the_url_is_tried_again(fake_clock, site):
    site.queue["https://ghost.test/a"] = [
        answer(429, retry_after="5"),
        answer(200, "ok"),
    ]
    f = make_fetcher(fake_clock)
    got = f.get("https://ghost.test/a")
    assert got.status == 200  # noqa: PLR2004
    assert got.body == "ok"
    first, second = site.page_starts()
    assert second - first >= 5  # noqa: PLR2004


def test_retry_after_as_an_http_date(fake_clock, site):
    from email.utils import formatdate  # noqa: PLC0415

    when = formatdate(fake_clock.now + 2.0 + 20, usegmt=True)
    site.queue["https://ghost.test/a"] = [answer(503, retry_after=when), answer(200)]
    f = make_fetcher(fake_clock)
    f.get("https://ghost.test/a")
    first, second = site.page_starts()
    assert second - first >= 19  # noqa: PLR2004


def test_retry_after_is_capped_at_300_seconds(fake_clock, site):
    site.queue["https://ghost.test/a"] = [answer(429, retry_after="86400"), answer(200)]
    f = make_fetcher(fake_clock, wait_s=1000)
    f.get("https://ghost.test/a")
    first, second = site.page_starts()
    assert 300 <= second - first < 302  # noqa: PLR2004


def test_a_long_retry_after_is_host_busy_past_wait_s(fake_clock, site):
    site.queue["https://ghost.test/a"] = [answer(429, retry_after="120"), answer(200)]
    f = make_fetcher(fake_clock, wait_s=30)
    with pytest.raises(HostBusyError):
        f.get("https://ghost.test/a")
    assert len(site.starts) == 1


def test_three_5xx_give_up_with_the_status(fake_clock, site):
    site.queue["https://ghost.test/a"] = [answer(503)]
    f = make_fetcher(fake_clock)
    got = f.get("https://ghost.test/a")
    assert got.status == 503  # noqa: PLR2004
    assert len(site.starts) == 3  # noqa: PLR2004
    first, second, third = site.page_starts()
    # doubling backoff between tries
    assert third - second > second - first


def test_backoff_resets_after_a_success(settings, fake_clock, site):
    settings.MIGRATION_HOST_DELAY_MS = 1000
    site.queue["https://ghost.test/a"] = [answer(500), answer(200)]
    f = make_fetcher(fake_clock)
    f.get("https://ghost.test/a")
    f.get("https://ghost.test/b")
    starts = site.page_starts()
    assert starts[2] - starts[1] == 1.0


def test_a_feed_ingest_timeout_is_tried_again(fake_clock, site, monkeypatch):
    calls = []

    def slow(url, accept=None):
        if url.endswith("/robots.txt"):
            return answer(404, url=url)
        calls.append(url)
        if len(calls) == 1:
            msg = "slow"
            raise httpx.ReadTimeout(msg)
        return answer(200, "ok", url=url)

    monkeypatch.setattr(ingest_client, "fetch_text", slow)
    got = make_fetcher(fake_clock).get("https://ghost.test/a")
    assert got.status == 200  # noqa: PLR2004
    assert len(calls) == 2  # noqa: PLR2004


def test_404_is_not_retried(fake_clock, site):
    site.queue["https://ghost.test/a"] = [answer(404)]
    site.queue["https://ghost.test/b"] = [answer(410)]
    f = make_fetcher(fake_clock)
    assert f.get("https://ghost.test/a").status == 404  # noqa: PLR2004
    assert f.get("https://ghost.test/b").status == 410  # noqa: PLR2004
    assert len(site.starts) == 2  # noqa: PLR2004


def test_inspect_returns_the_page(fake_clock, site):
    got = make_fetcher(fake_clock).inspect("https://ghost.test/a")
    assert got.status == 200  # noqa: PLR2004
    assert got.page == {"title": "t"}


def test_two_fetchers_never_fetch_one_host_at_once(fake_clock, site):
    cache.add("migration:host:ghost.test", 1, timeout=120)
    f = make_fetcher(fake_clock, wait_s=30)
    with pytest.raises(HostBusyError):
        f.get("https://ghost.test/a")
    assert site.starts == []

    # Released while this one waits: it goes next.
    sleeps = []

    def release():
        sleeps.append(fake_clock.now)
        if len(sleeps) == 3:  # noqa: PLR2004
            cache.delete("migration:host:ghost.test")

    fake_clock.on_sleep = release
    assert make_fetcher(fake_clock, wait_s=30).get("https://ghost.test/a").status == 200  # noqa: PLR2004
    assert cache.get("migration:host:ghost.test") is None


def test_robots_disallow_for_the_token_is_obeyed(fake_clock, site):
    site.robots = answer(
        200,
        "User-agent: PermaPressArchive\nDisallow: /private/\n",
        content_type="text/plain",
    )
    f = make_fetcher(fake_clock)
    assert f.get("https://ghost.test/private/a").status == 0
    assert f.inspect("https://ghost.test/private/b").status == 0
    assert not f.allowed("https://ghost.test/private/a")
    assert f.allowed("https://ghost.test/public")
    assert site.starts == []


def test_robots_rules_for_other_agents_dont_apply(fake_clock, site):
    site.robots = answer(
        200,
        "User-agent: Googlebot\nDisallow: /\n\nUser-agent: *\nDisallow: /tmp/\n",
        content_type="text/plain",
    )
    f = make_fetcher(fake_clock)
    assert f.allowed("https://ghost.test/a-post")
    assert not f.allowed("https://ghost.test/tmp/x")


def test_robots_is_read_once_and_cached(fake_clock, site, monkeypatch):
    reads = []
    real = site.fetch_text

    def counting(url, accept=None):
        if url.endswith("/robots.txt"):
            reads.append(url)
        return real(url, accept)

    monkeypatch.setattr(ingest_client, "fetch_text", counting)
    make_fetcher(fake_clock).get("https://ghost.test/a")
    make_fetcher(fake_clock).get("https://ghost.test/b")
    assert reads == [ROBOTS]


def test_robots_5xx_is_a_busy_host_and_4xx_allows(fake_clock, site):
    site.robots = answer(503, content_type="text/plain")
    f = make_fetcher(fake_clock)
    # Unreachable rules aren't a refusal: the caller waits and tries again.
    with pytest.raises(HostBusyError) as exc:
        f.allowed("https://ghost.test/a")
    assert exc.value.retry_in >= 60  # noqa: PLR2004
    with pytest.raises(HostBusyError):
        f.get("https://ghost.test/a")
    assert cache.get("migration:robots:ghost.test") is None

    fake_clock.sleep(300)  # past the 503s' backoff
    site.robots = answer(403, content_type="text/plain")
    assert make_fetcher(fake_clock).allowed("https://ghost.test/a")


def test_a_redirect_that_goes_nowhere_is_read_once(fake_clock, site):
    # feed-ingest answers a loop, or a redirect without Location, with its 3xx.
    url = "https://ghost.test/loop"
    site.queue[url] = [answer(302)]
    got = make_fetcher(fake_clock).get(url)
    assert got.status == 302  # noqa: PLR2004
    assert not got.ok
    assert [u for u, _ in site.starts] == [url]


def test_a_robots_redirect_that_goes_nowhere_allows(fake_clock, site):
    site.robots = answer(302, content_type="text/plain")
    assert make_fetcher(fake_clock).allowed("https://ghost.test/a")


def test_a_refused_url_raises(fake_clock, monkeypatch):
    def refuse(url, accept=None):
        msg = "URL host is not allowed"
        raise ingest_client.FetchRefusedError(msg)

    monkeypatch.setattr(ingest_client, "fetch_text", refuse)
    with pytest.raises(ingest_client.FetchRefusedError) as exc:
        make_fetcher(fake_clock).get("https://ghost.test/a")
    assert exc.value.reason == "URL host is not allowed"


def test_ingest_client_maps_a_400_to_fetch_refused(settings):
    settings.FEED_INGEST_URL = "http://feed-ingest:1986"
    res = httpx.Response(
        400,
        json={"error": "URL host is not allowed"},
        request=httpx.Request("POST", "http://feed-ingest:1986/fetch-text"),
    )
    client = mock.MagicMock()
    client.__enter__.return_value.post.return_value = res
    with (
        mock.patch.object(ingest_client.httpx, "Client", return_value=client),
        pytest.raises(ingest_client.FetchRefusedError) as exc,
    ):
        ingest_client.fetch_text("http://10.0.0.1/")
    assert exc.value.reason == "URL host is not allowed"


def test_user_agent_token_matches_the_header_feed_ingest_sends():
    root = Path(fetching.__file__).resolve().parents[3]
    src = (root / "services/feed-ingest/src/fetchText.js").read_text()
    ua = re.search(r"ARCHIVE_UA = '([^']+)'", src).group(1)
    assert ua.split("/")[0] == fetching.USER_AGENT_TOKEN == "PermaPressArchive"


def test_a_feed_ingest_4xx_is_a_status_not_an_error(fake_clock, monkeypatch):
    def too_large(url, accept=None):
        request = httpx.Request("POST", "http://feed-ingest/fetch-text")
        response = httpx.Response(413, request=request)
        msg = "too large"
        raise httpx.HTTPStatusError(msg, request=request, response=response)

    monkeypatch.setattr(ingest_client, "fetch_text", too_large)
    got = make_fetcher(fake_clock).get("https://ghost.test/sitemap.xml")
    assert got.status == 413  # noqa: PLR2004
    assert not got.ok
