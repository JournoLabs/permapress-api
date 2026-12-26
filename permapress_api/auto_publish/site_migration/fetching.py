"""Polite reads of an author's site for Re-publish.

Every read goes through feed-ingest. One request at a time per host, across every
worker: the host's turn is a cache key taken with ``add`` and the earliest start of the
next request is kept beside it. After a 429 or 503 the next request waits for
``Retry-After`` (capped at 300 s); after other 5xx, a doubling backoff. A 429, 5xx or
timeout is tried three times in all. ``robots.txt`` is obeyed for the token
``PermaPressArchive``. A Fetcher that reads inside a web request has a budget, past
which it raises ``OverBudgetError``; one in a Celery task has none.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from email.utils import parsedate_to_datetime
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import httpx
from django.conf import settings
from django.core.cache import cache

from permapress_api.auto_publish import ingest_client

if TYPE_CHECKING:
    from collections.abc import Callable

    # A read through feed-ingest, given the seconds it may take (None: its own limit).
    type Call = Callable[[float | None], dict[str, Any]]

USER_AGENT_TOKEN = "PermaPressArchive"  # noqa: S105 (robots.txt's agent token)

TRIES = 3
LOCK_TIMEOUT_S = 120
RETRY_AFTER_CAP_S = 300
BACKOFF_CAP_S = 60
ROBOTS_CACHE_S = 60 * 60
POLL_S = 0.25
TIMEOUT_STATUS = 504
# The status of a page robots.txt keeps us from reading: nothing was asked of the site.
ROBOTS_REFUSED = 0
# How long to wait when robots.txt can't be read.
ROBOTS_RETRY_S = 60.0
NOT_RETRIED = frozenset({404, 410})
# What Approve, Run test and Sample may spend on the author's site, and Run test on
# the pages and files its map reads. Auto-publish's Run test has the same for its feed,
# pages and files.
REQUEST_BUDGET_S = 25
# With less than this left of the budget, no read starts.
MIN_READ_S = 0.5


class HostBusyError(Exception):
    """The host's turn didn't come within ``wait_s``."""

    def __init__(self, host: str, retry_in: float) -> None:
        super().__init__(f"{host} is busy; try again in {retry_in:.0f}s")
        self.host = host
        self.retry_in = retry_in


class OverBudgetError(Exception):
    """The Fetcher's budget ran out before ``url`` was read. Says nothing about it."""

    def __init__(self, url: str) -> None:
        super().__init__(f"No time left to read {url}")
        self.url = url


@dataclass
class Fetched:
    url: str
    final_url: str
    status: int
    content_type: str
    body: str
    page: dict[str, Any] | None = None

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300  # noqa: PLR2004

    @property
    def refused_by_robots(self) -> bool:
        return self.status == ROBOTS_REFUSED


def robots_reason(site: str, page: str = "this page") -> str:
    return f"{site}'s robots.txt doesn't let PermaPress read {page}."


def unreadable_reason(got: Fetched, site: str) -> str:
    """Why a page that isn't ``ok`` couldn't be read, as the author sees it."""
    status = got.status
    if got.refused_by_robots:
        return robots_reason(site)
    if status in (404, 410):
        return f"The page is gone from {site} ({status})."
    if status == 429 or status >= 500:  # noqa: PLR2004
        return f"{site} didn't answer ({status})."
    return f"{site} answered {status}."


def _host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _turn_key(host: str) -> str:
    """``example.com`` and ``www.example.com`` are one site: they share one turn."""
    return host.removeprefix("www.")


def _origin(url: str) -> str:
    parts = urlsplit(url)
    return f"{parts.scheme}://{parts.netloc}"


def _retryable(status: int) -> bool:
    return status == 429 or status >= 500  # noqa: PLR2004


def _delay_s() -> float:
    return max(int(settings.MIGRATION_HOST_DELAY_MS), 0) / 1000


class Fetcher:
    """One run's reader. Robots rules are kept per host for the Fetcher's life.

    ``budget_s`` counts from now and covers everything the Fetcher does: waits for a
    host's turn and its next slot, every read and every retry.
    """

    def __init__(
        self,
        *,
        user_agent_token: str = USER_AGENT_TOKEN,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
        wait_s: float = 30,
        budget_s: float | None = None,
    ) -> None:
        # Wall time, not monotonic: the next start is shared with other processes.
        self.token = user_agent_token
        self.clock = clock
        self.sleep = sleep
        self.wait_s = wait_s
        self.deadline = None if budget_s is None else clock() + budget_s
        self._robots: dict[str, RobotFileParser | bool] = {}

    # --- public -------------------------------------------------------------

    def get(self, url: str, accept: str | None = None) -> Fetched:
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        return self._fetch(
            url,
            lambda t: ingest_client.fetch_text(url, accept, timeout=t),
        )

    def inspect(self, url: str) -> Fetched:
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        return self._fetch(
            url,
            lambda t: ingest_client.inspect_page(url, timeout=t),
        )

    def extract(self, url: str) -> Fetched:
        """A post's body at its turn: ``page`` is feed-ingest's extract."""
        if not self.allowed(url):
            return Fetched(url, url, ROBOTS_REFUSED, "", "")
        return self._fetch(
            url,
            lambda t: ingest_client.extract_for_archive(url, timeout=t),
        )

    def allowed(self, url: str) -> bool:
        host = _host(url)
        rules = self._robots.get(host)
        if rules is None:
            rules = self._read_robots(url)
            self._robots[host] = rules
        if isinstance(rules, bool):
            return rules
        return rules.can_fetch(self.token, url)

    # --- robots.txt (RFC 9309) ------------------------------------------------

    def _read_robots(self, url: str) -> RobotFileParser | bool:
        host = _host(url)
        key = f"migration:robots:{host}"
        cached = cache.get(key)
        if cached is None:
            robots_url = f"{_origin(url)}/robots.txt"
            got = self._fetch(
                robots_url,
                lambda t: ingest_client.fetch_text(robots_url, "text/plain", timeout=t),
            )
            if got.ok:
                cached = {"allow": None, "body": got.body}
            elif got.status < 500 and got.status != 429:  # noqa: PLR2004
                cached = {"allow": True, "body": ""}
            else:
                # Unreachable rules aren't a refusal: the caller waits and comes back,
                # as for a busy host, and reads them again then.
                raise HostBusyError(host, ROBOTS_RETRY_S)
            cache.set(key, cached, timeout=ROBOTS_CACHE_S)
        if cached["allow"] is not None:
            return bool(cached["allow"])
        parser = RobotFileParser()
        parser.parse(str(cached["body"]).splitlines())
        parser.modified()
        return parser

    # --- the budget -----------------------------------------------------------

    def within_budget[T](self, url: str, call: Callable[[float | None], T]) -> T:
        """A read of a feed, or one the map makes, given what is left of the budget.

        Not a read of the archive: no robots.txt, no turn, no retry.
        """
        if self._spent():
            raise OverBudgetError(url)
        try:
            return call(self._left())
        except httpx.TimeoutException as exc:
            if self._spent():
                raise OverBudgetError(url) from exc
            raise

    def _left(self) -> float | None:
        return None if self.deadline is None else self.deadline - self.clock()

    def _spent(self, wait: float = 0) -> bool:
        """Whether too little of the budget is left to start a read after ``wait``."""
        left = self._left()
        return left is not None and left - wait < MIN_READ_S

    # --- the host's turn ------------------------------------------------------

    def _fetch(self, url: str, call: Call) -> Fetched:
        host = _host(url)
        got: Fetched | None = None
        for _ in range(TRIES):
            got = self._one(host, url, call)
            if not _retryable(got.status):
                return got
        assert got is not None
        return got

    def _one(self, host: str, url: str, call: Call) -> Fetched:
        lock = f"migration:host:{_turn_key(host)}"
        self._take_turn(host, url, lock)
        try:
            self._wait_for_next(host, url, lock)
            try:
                body = call(self._left())
            except httpx.TimeoutException as exc:
                if self._spent():
                    # We hung up, so the site hasn't failed: no backoff, only the gap.
                    self._keep_gap(lock, _delay_s())
                    raise OverBudgetError(url) from exc
                body = {"status": TIMEOUT_STATUS}
            except httpx.HTTPStatusError as exc:
                # feed-ingest's own answer (413 past its size limit, say): a status
                # like any other, retried only when 429 or 5xx.
                body = {"status": exc.response.status_code}
            got = Fetched(
                url=url,
                final_url=str(body.get("finalUrl") or url),
                status=int(body["status"]),
                content_type=str(body.get("contentType") or ""),
                body=str(body.get("body") or ""),
                page=body.get("page") if isinstance(body.get("page"), dict) else None,
            )
            self._set_next(lock, got.status, body.get("retryAfter"))
            return got
        finally:
            cache.delete(lock)

    def _take_turn(self, host: str, url: str, lock: str) -> None:
        deadline = self.clock() + self.wait_s
        while not cache.add(lock, 1, timeout=LOCK_TIMEOUT_S):
            if self.clock() >= deadline:
                raise HostBusyError(host, POLL_S)
            if self._spent():
                raise OverBudgetError(url)
            self.sleep(POLL_S)

    def _wait_for_next(self, host: str, url: str, lock: str) -> None:
        next_at = float(cache.get(f"{lock}:next") or 0)
        wait = max(next_at - self.clock(), 0)
        if wait > self.wait_s:
            raise HostBusyError(host, wait)
        if self._spent(wait):
            raise OverBudgetError(url)
        if wait:
            self.sleep(wait)

    def _set_next(self, lock: str, status: int, retry_after: Any) -> None:
        fails_key = f"{lock}:fails"
        now = self.clock()
        if not _retryable(status):
            cache.delete(fails_key)
            gap = _delay_s()
        else:
            fails = int(cache.get(fails_key) or 0) + 1
            cache.set(fails_key, fails, timeout=60 * 60)
            waited = (
                self._retry_after_s(retry_after, now) if status in (429, 503) else None
            )
            if waited is not None:
                gap = min(max(waited, _delay_s()), RETRY_AFTER_CAP_S)
            else:
                gap = min(_delay_s() * 2**fails, BACKOFF_CAP_S)
        self._keep_gap(lock, gap)

    def _keep_gap(self, lock: str, gap: float) -> None:
        next_at = self.clock() + gap
        cache.set(f"{lock}:next", next_at, timeout=int(RETRY_AFTER_CAP_S + 60))

    @staticmethod
    def _retry_after_s(value: Any, now: float) -> float | None:
        if value is None:
            return None
        text = str(value).strip()
        if text.isdigit():
            return float(text)
        try:
            when = parsedate_to_datetime(text)
        except TypeError, ValueError:
            return None
        return max(when.timestamp() - now, 0.0)
