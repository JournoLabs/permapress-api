"""Each item a feed publishes needs the link back (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from celery.exceptions import Retry
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.run_sweep import sweep
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.auto_publish.tests.linked_site import FEED
from permapress_api.auto_publish.tests.linked_site import LINK
from permapress_api.auto_publish.tests.linked_site import PUBLICATION
from permapress_api.auto_publish.tests.linked_site import WALLET
from permapress_api.auto_publish.tests.linked_site import Site
from permapress_api.auto_publish.tests.linked_site import post
from permapress_api.auto_publish.tests.linked_site import serve
from permapress_api.chain_rpc import ChainUnavailableError

pytestmark = pytest.mark.django_db
Status = FeedItemRun.Status
SERVICES = "permapress_api.auto_publish.services"
# Queued for the publish worker: as far as mapping takes an item.
PUBLISHES = Status.AWAITING_SIGNER
GONE = "mag.test no longer links to your PermaPress page."
NEVER = "mag.test doesn't link to your PermaPress page."
UNREAD = "Couldn't read mag.test to check its link."
RETRYING = f"{UNREAD} Trying again."


@pytest.fixture
def site(settings):
    cache.clear()
    site = Site()
    with serve(site, settings):
        yield site


@pytest.fixture(autouse=True)
def _worker(sidecar):
    """Messages wait in a list; ``drain`` runs them in order, as one worker would."""
    with (
        mock.patch(f"{SERVICES}.wallet_is_premium", return_value=True),
        mock.patch(f"{SERVICES}._map_and_queue", _publishes),
    ):
        yield


def _publishes(run, claim, **_kwargs) -> None:
    claim.write(run, status=PUBLISHES, error="")


class Worker:
    def __init__(self) -> None:
        self.queue: list = []
        self.checks = 0

    def map(self, run_id, link_checked=False) -> None:  # noqa: FBT002
        self.queue.append(lambda: map_run(run_id, link_checked=link_checked))

    def check(self, link_id, asked=False) -> None:  # noqa: FBT002
        self.checks += 1
        self.queue.append(lambda: feed_links.run_check(link_id, asked=asked))

    def drain(self) -> None:
        while self.queue:
            self.queue.pop(0)()


@pytest.fixture(autouse=True)
def worker():
    w = Worker()
    with (
        mock.patch.object(tasks.map_feed_item, "delay", w.map),
        mock.patch.object(
            tasks.map_feed_item,
            "apply_async",
            lambda args, **_kw: w.map(*args),
        ),
        mock.patch.object(tasks.check_feed_link, "delay", w.check),
        mock.patch.object(tasks.send_feed_link_held_email, "delay"),
    ):
        yield w


def feed(**fields) -> FeedPipeline:
    return FeedPipeline.objects.create(
        **{
            "wallet_address": WALLET,
            "publication_seed_uid": PUBLICATION,
            "feed_url": FEED,
            "mapping_document": REPUBLISH_MAP,
            "enabled": True,
            "link_required_from": timezone.now() - timedelta(days=60),
            **fields,
        },
    )


def linked(ago: timedelta | None, **fields) -> FeedLink:
    row = feed_links.link_for(WALLET, PUBLICATION, FEED)
    row.site = "https://mag.test/"
    if ago is not None:
        row.passed_at = row.checked_at = timezone.now() - ago
        row.state = FeedLink.State.PASSED
    for name, value in fields.items():
        setattr(row, name, value)
    row.save()
    return row


def arrive(pipeline: FeedPipeline, worker: Worker, n: int = 1) -> FeedItemRun:
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=f"p{n}",
        raw_item=post(n),
    )
    worker.map(run.pk)
    worker.drain()
    run.refresh_from_db()
    return run


HOURS_25 = timedelta(hours=25)


@pytest.mark.parametrize(
    ("ago", "home", "status", "outcome", "sentence"),
    [
        (HOURS_25, LINK, 200, PUBLISHES, ""),
        (None, LINK, 200, PUBLISHES, ""),
        (HOURS_25, "", 200, Status.HELD, GONE),
        (None, "", 200, Status.HELD, NEVER),
        (timedelta(days=6, hours=23), LINK, 503, PUBLISHES, ""),
        (timedelta(days=7, hours=1), LINK, 503, Status.DETECTED, RETRYING),
        (None, LINK, 503, Status.DETECTED, RETRYING),
    ],
)
def test_what_the_check_does_to_the_item(  # noqa: PLR0913, PLR0917
    site,
    worker,
    ago,
    home,
    status,
    outcome,
    sentence,
):
    linked(ago)
    site.home, site.status = home, status
    pipeline = feed()
    run = arrive(pipeline, worker)
    assert (run.status, run.error) == (outcome, sentence)
    assert site.checks == 1
    pipeline.refresh_from_db()
    assert pipeline.enabled


def test_a_pass_is_good_for_24_hours(site, worker):
    linked(timedelta(hours=23))
    site.home = ""
    assert arrive(feed(), worker).status == PUBLISHES
    assert site.checks == 0


def test_a_link_known_to_be_gone_is_looked_for_whatever_the_last_pass(site, worker):
    now = timezone.now()
    linked(timedelta(hours=2), state=FeedLink.State.NOT_FOUND, missing_since=now)
    site.status = 503
    # Gone and now unreadable: the 7 days are for a site last seen with its link.
    assert arrive(feed(), worker).error == RETRYING


def later(worker, minutes: int) -> None:
    """Move every stored time back, then sweep as beat would."""
    by = timedelta(minutes=minutes)
    FeedItemRun.objects.update(
        queued_at=F("queued_at") - by,
        created_at=F("created_at") - by,
    )
    FeedLink.objects.update(
        checked_at=F("checked_at") - by,
        unread_since=F("unread_since") - by,
    )
    sweep(timezone.now())
    worker.drain()


def test_an_outage_that_ends_within_the_hour_holds_nothing(site, worker):
    linked(None)
    site.status = 503
    run = arrive(feed(), worker)
    later(worker, 8)
    later(worker, 8)
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.DETECTED, RETRYING)
    assert site.checks == 3  # noqa: PLR2004
    site.status = 200
    later(worker, 8)
    run.refresh_from_db()
    assert (run.status, run.error) == (PUBLISHES, "")
    assert FeedLink.objects.get().unread_since is None
    tasks.send_feed_link_held_email.delay.assert_not_called()


def test_an_outage_of_an_hour_holds_the_items_and_sends_one_email(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    first, second = arrive(pipeline, worker, 1), arrive(pipeline, worker, 2)
    for _ in range(7):
        later(worker, 8)
    first.refresh_from_db()
    assert first.status == Status.DETECTED
    later(worker, 8)
    for run in (first, second):
        run.refresh_from_db()
        assert (run.status, run.error) == (Status.HELD, UNREAD)
    tasks.send_feed_link_held_email.delay.assert_called_once()
    # The same outage: a new item, or Try again, is held after one read.
    assert arrive(pipeline, worker, 3).status == Status.HELD


def test_an_old_outage_doesnt_use_up_a_new_ones_retries(site, worker):
    week = timezone.now() - timedelta(days=7)
    failed = FeedLink.State.FAILED
    linked(None, state=failed, checked_at=week, unread_since=week)
    site.status = 503
    assert arrive(feed(), worker).status == Status.DETECTED


def test_a_link_found_gone_during_the_retries_holds_at_once(site, worker):
    linked(None)
    site.status = 503
    run = arrive(feed(), worker)
    site.status, site.home = 200, ""
    later(worker, 8)
    run.refresh_from_db()
    assert (run.status, run.error) == (Status.HELD, NEVER)


def test_a_feed_turned_off_during_the_retries_stops_trying(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    run = arrive(pipeline, worker)
    FeedPipeline.objects.update(enabled=False)
    later(worker, 8)
    run.refresh_from_db()
    assert run.status == Status.FAILED
    assert site.checks == 1


def test_when_the_chain_cant_be_read_the_item_waits(site, worker):
    linked(HOURS_25)
    site.chain.side_effect = ChainUnavailableError("down")
    run = FeedItemRun.objects.create(pipeline=feed(), item_key="p1", raw_item=post(1))
    worker.map(run.pk)
    with pytest.raises(ChainUnavailableError):
        worker.drain()
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    # The retry finds the chain back.
    site.chain.side_effect = None
    worker.check(FeedLink.objects.get().pk)
    worker.drain()
    run.refresh_from_db()
    assert run.status == PUBLISHES


def test_a_feed_with_nothing_new_is_never_checked(site, worker):
    linked(HOURS_25)
    feed_xml = mock.patch(f"{SERVICES}.fetch_feed_xml", return_value="<rss/>")
    with feed_xml, mock.patch(f"{SERVICES}.parse_feed_xml", return_value=[]):
        poll_pipeline(feed())
    worker.drain()
    assert site.checks == 0


def test_several_new_items_in_one_poll_check_the_site_once(site, worker):
    linked(HOURS_25)
    items = [post(n) for n in range(5)]
    feed_xml = mock.patch(f"{SERVICES}.fetch_feed_xml", return_value="<rss/>")
    with feed_xml, mock.patch(f"{SERVICES}.parse_feed_xml", return_value=items):
        assert poll_pipeline(feed()) == len(items)
    worker.drain()
    assert site.checks == 1
    assert worker.checks == 1
    assert set(FeedItemRun.objects.values_list("status", flat=True)) == {PUBLISHES}


def test_an_item_that_arrives_during_a_check_goes_on_with_it(site, worker):
    link = linked(HOURS_25)
    pipeline = feed()
    first = FeedItemRun.objects.create(pipeline=pipeline, item_key="a", raw_item={})
    late = []
    real = site.fetcher

    def slow(**kwargs):
        run = FeedItemRun.objects.create(pipeline=pipeline, item_key="b", raw_item={})
        late.append(run)
        map_run(run.pk)
        return real(**kwargs)

    map_run(first.pk)
    with mock.patch.object(feed_links, "Fetcher", slow):
        feed_links.run_check(link.pk)
    worker.drain()
    for run in (first, *late):
        run.refresh_from_db()
        assert run.status == PUBLISHES
    assert site.checks == 1


def test_a_second_check_of_a_link_being_checked_leaves_it_to_the_first(site):
    link = linked(HOURS_25)
    cache.add(feed_links._lock_key(link.pk), 1)  # noqa: SLF001
    feed_links.run_check(link.pk, asked=True)
    assert site.checks == 0


def test_a_worker_that_dies_during_a_check_loses_no_item(site, worker):
    linked(HOURS_25)
    run = FeedItemRun.objects.create(pipeline=feed(), item_key="p1", raw_item=post(1))
    map_run(run.pk)
    worker.queue.clear()  # The check's message died with its worker.
    run.refresh_from_db()
    assert run.status == Status.DETECTED
    cache.clear()  # Five minutes pass, and the queued check no longer stands.
    long_ago = timezone.now() - timedelta(hours=1)
    FeedItemRun.objects.update(queued_at=long_ago, created_at=long_ago)
    sweep(timezone.now())
    worker.drain()
    run.refresh_from_db()
    assert run.status == PUBLISHES


def test_later_items_are_held_too_and_try_again_reads_the_site_again(site, worker):
    linked(HOURS_25)
    pipeline = feed()
    site.home = ""
    first, second = arrive(pipeline, worker, 1), arrive(pipeline, worker, 2)
    assert first.status == second.status == Status.HELD

    site.home = LINK
    third = arrive(pipeline, worker, 3)
    assert third.status == PUBLISHES
    first.refresh_from_db()
    assert first.status == Status.HELD  # It waits to be asked (0248).

    retry_run(first)
    worker.map(first.pk)
    worker.drain()
    first.refresh_from_db()
    assert first.status == PUBLISHES


def test_try_again_right_after_a_hold_finds_the_link_put_back(site, worker):
    linked(HOURS_25)
    site.home = ""
    run = arrive(feed(), worker)
    before = site.checks
    site.home = LINK
    retry_run(run)
    worker.map(run.pk)
    worker.drain()
    run.refresh_from_db()
    assert run.status == PUBLISHES
    assert site.checks == before + 1


@pytest.mark.parametrize("required", [None, timedelta(days=1)])
def test_before_the_date_nothing_is_checked_or_held(site, worker, required):
    site.home = ""
    at = None if required is None else timezone.now() + required
    assert arrive(feed(link_required_from=at), worker).status == PUBLISHES
    assert site.checks == 0


def test_a_check_leaves_a_feed_still_in_its_30_days_alone(site, worker):
    """Two pipelines may map one feed to one publication (0128)."""
    link = linked(HOURS_25)
    later = feed(link_required_from=timezone.now() + timedelta(days=5))
    waiting = FeedItemRun.objects.create(pipeline=later, item_key="x", raw_item={})
    site.home = ""
    feed_links.run_check(link.pk, asked=True)
    worker.drain()
    waiting.refresh_from_db()
    assert waiting.status == Status.DETECTED


def test_a_republish_run_is_never_checked(site, worker, migration):
    pipeline = feed()
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        migration=migration,
        item_key="r",
        raw_item={},
    )
    with mock.patch(f"{SERVICES}._map_republish_run") as republish:
        map_run(run.pk)
    republish.assert_called_once()
    assert site.checks == 0


def test_another_feeds_item_maps_while_a_check_runs(site, worker):
    linked(HOURS_25)
    waiting = FeedItemRun.objects.create(pipeline=feed(), item_key="w", raw_item={})
    map_run(waiting.pk)
    other = feed(feed_url="https://other.test/feed", link_required_from=None)
    run = FeedItemRun.objects.create(pipeline=other, item_key="o", raw_item={})
    map_run(run.pk)
    run.refresh_from_db()
    waiting.refresh_from_db()
    assert run.status == PUBLISHES
    assert waiting.status == Status.DETECTED


def test_with_the_flag_off_nothing_is_checked(site, worker, settings):
    settings.PERMAPRESS_ENV = "production"
    site.home = ""
    assert arrive(feed(), worker).status == PUBLISHES
    assert site.checks == 0


def test_try_again_checks_at_once_after_two_checks_overlapped(site, worker):
    row = linked(HOURS_25)
    pipeline = feed()
    site.home = ""
    first = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="a",
        raw_item=post(1),
    )
    fetcher = site.fetcher

    def while_another_item_arrives(**kwargs):
        second = FeedItemRun.objects.create(
            pipeline=pipeline,
            item_key="b",
            raw_item=post(2),
        )
        map_run(second.pk)
        worker.queue.pop()()
        return fetcher(**kwargs)

    map_run(first.pk)
    worker.queue.clear()
    with mock.patch.object(feed_links, "Fetcher", while_another_item_arrives):
        assert feed_links.run_check(row.pk)
    worker.drain()
    first.refresh_from_db()
    assert first.status == Status.HELD

    site.home = LINK
    retry_run(first)
    worker.map(first.pk)
    worker.drain()
    first.refresh_from_db()
    assert first.status == PUBLISHES


def test_a_check_that_finds_the_lock_taken_looks_again_later(site):
    row = linked(None)
    cache.add(feed_links._lock_key(row.pk), 1)  # noqa: SLF001
    with (
        mock.patch.object(tasks.check_feed_link, "retry", side_effect=Retry) as again,
        pytest.raises(Retry),
    ):
        tasks.check_feed_link(row.pk)
    assert again.call_args.kwargs["countdown"] * 3 > feed_links.LOCK_S
