"""A changed item needs the link back before its update publishes (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.core.cache import cache
from django.db.models import F
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.item_updates import FEED_OFF
from permapress_api.auto_publish.item_updates import OFF_AT_TURN_ON
from permapress_api.auto_publish.item_updates import WENT_BACK
from permapress_api.auto_publish.item_updates import UpdateActionRefusedError
from permapress_api.auto_publish.item_updates import admit_update
from permapress_api.auto_publish.item_updates import leave_update
from permapress_api.auto_publish.item_updates import publish_held_update
from permapress_api.auto_publish.item_updates import record_turn_on_baseline
from permapress_api.auto_publish.item_updates import settle_updates
from permapress_api.auto_publish.item_updates import track_item_changes
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import map_run
from permapress_api.auto_publish.tasks import sweep_stalled_runs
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
Status = FeedItemUpdate.Status
Hold = FeedItemUpdate.Hold
UPDATES = "permapress_api.auto_publish.item_updates"
SERVICES = "permapress_api.auto_publish.services"
# Queued for a publish turn: as far as these tests take an update.
PUBLISHES = Status.AWAITING_SIGNER
GONE = "mag.test no longer links to your PermaPress page."
NEVER = "mag.test doesn't link to your PermaPress page."
UNREAD = "Couldn't read mag.test to check its link."
RETRYING = f"{UNREAD} Trying again."
HOURS_25 = timedelta(hours=25)
SEED = "0x" + "5e" * 32
SENDER = "0x00000000000000000000000000000000000000cc"


@pytest.fixture
def site(settings):
    cache.clear()
    site = Site()
    with serve(site, settings):
        yield site


@pytest.fixture(autouse=True)
def lookup():
    """What feed-publish says landed under an update's key."""
    with mock.patch(f"{UPDATES}.lookup_nonce_key") as ask:
        ask.return_value = {"outcome": "none"}
        yield ask


@pytest.fixture(autouse=True)
def compose():
    with (
        mock.patch(f"{SERVICES}.wallet_is_premium", return_value=True),
        mock.patch(f"{UPDATES}.wallet_is_premium", return_value=True),
        mock.patch(
            f"{SERVICES}._map_and_queue",
            lambda run, claim, **_kw: claim.write(run, status="awaiting_signer"),
        ),
        mock.patch(
            f"{UPDATES}.compose_property_bag",
            side_effect=lambda _pipeline, raw, **_kw: bag(raw),
        ) as composed,
    ):
        yield composed


class Worker:
    """Messages wait in a list; ``drain`` runs them in order, as one worker would."""

    def __init__(self) -> None:
        self.queue: list = []
        self.checks = 0
        self.published: list[int] = []

    def map(self, run_id, link_checked=False) -> None:  # noqa: FBT002
        self.queue.append(lambda: map_run(run_id, link_checked=link_checked))

    def admit(self, update_id, link_checked=False) -> None:  # noqa: FBT002
        self.queue.append(lambda: admit_update(update_id, link_checked=link_checked))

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
            lambda args, **_: w.map(*args),
        ),
        mock.patch.object(tasks.admit_feed_item_update, "delay", w.admit),
        mock.patch.object(
            tasks.admit_feed_item_update,
            "apply_async",
            lambda args, **_: w.admit(*args),
        ),
        mock.patch.object(tasks.check_feed_link, "delay", w.check),
        mock.patch.object(tasks.publish_feed_item_update, "delay", w.published.append),
        mock.patch.object(tasks.publish_feed_item, "apply_async"),
        mock.patch.object(tasks.send_feed_link_held_email, "delay"),
        # The test's transaction never commits: send what waits for it at once.
        mock.patch(f"{UPDATES}.transaction.on_commit", lambda send, **_: send()),
    ):
        yield w


def bag(item: dict) -> dict:
    return {"title": item["title"], "slug": "s", "html": item["content"]}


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


def item(n: int = 1, title: str = "Fixed") -> dict:
    return {**post(n, body="<p>Same body.</p>"), "title": title}


def changed(pipeline: FeedPipeline, n: int = 1, **fields) -> FeedItemUpdate:
    """A published item that changed in the feed over 30 minutes ago."""
    was = item(n, "As published")
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=item_key_for(was),
        raw_item=was,
        source_item=was,
        property_bag=bag(was),
        status=FeedItemRun.Status.SEALED,
        seed_uid=SEED,
        head={"title": "0x" + "01" * 32},
        migration=fields.pop("migration", None),
    )
    return FeedItemUpdate.objects.create(
        run=run,
        **{
            "raw_item": item(n),
            "changed_fields": ["title"],
            "changed_at": timezone.now() - timedelta(hours=1),
            **fields,
        },
    )


def settle(pipeline: FeedPipeline, worker: Worker) -> None:
    """The end of a poll, then everything it queued."""
    settle_updates(pipeline, timezone.now())
    worker.drain()


def sent_before(pipeline: FeedPipeline, **fields) -> FeedItemUpdate:
    """An update whose last try timed out: it may have landed, or may yet."""
    return changed(
        pipeline,
        **{
            "status": Status.FAILED,
            "error": "timed out",
            "property_bag": bag(item()),
            "patch": {"title": "Fixed"},
            "nonce_from_block": 7,
            "nonce_sender": SENDER,
            **fields,
        },
    )


def read(update: FeedItemUpdate) -> tuple[str, str, str]:
    update.refresh_from_db()
    return (update.status, update.hold_reason, update.error)


def later(worker: Worker, minutes: int) -> None:
    """Move every stored time back, then sweep as beat would."""
    by = timedelta(minutes=minutes)
    FeedItemUpdate.objects.update(queued_at=F("queued_at") - by)
    FeedItemRun.objects.update(
        queued_at=F("queued_at") - by,
        created_at=F("created_at") - by,
    )
    FeedLink.objects.update(
        checked_at=F("checked_at") - by,
        unread_since=F("unread_since") - by,
    )
    sweep_stalled_runs()
    worker.drain()


# --- what the check does ---------------------------------------------------------


@pytest.mark.parametrize(
    ("ago", "home", "status", "outcome"),
    [
        (HOURS_25, LINK, 200, (PUBLISHES, "", "")),
        (None, LINK, 200, (PUBLISHES, "", "")),
        (HOURS_25, "", 200, (Status.HELD, Hold.LINK, GONE)),
        (None, "", 200, (Status.HELD, Hold.LINK, NEVER)),
        (timedelta(days=6, hours=23), LINK, 503, (PUBLISHES, "", "")),
        (timedelta(days=7, hours=1), LINK, 503, (Status.CHECKING, "", RETRYING)),
        (None, LINK, 503, (Status.CHECKING, "", RETRYING)),
    ],
)
def test_what_the_check_does_to_the_update(  # noqa: PLR0913, PLR0917
    site,
    worker,
    ago,
    home,
    status,
    outcome,
):
    linked(ago)
    site.home, site.status = home, status
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    assert read(update) == outcome
    assert site.checks == 1
    assert worker.published == ([update.pk] if outcome[0] == PUBLISHES else [])


def test_a_pass_under_24_hours_old_lets_it_go_on(site, worker):
    linked(timedelta(hours=23))
    site.home = ""
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    assert read(update) == (PUBLISHES, "", "")
    assert (site.checks, worker.checks) == (0, 0)


def test_the_poll_itself_never_reads_the_site(site, worker):
    linked(HOURS_25)
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    assert read(update) == (Status.CHECKING, "", "")
    assert site.checks == 0
    # Nor does the next poll settle it a second time while it waits.
    settle_updates(pipeline, timezone.now())
    worker.drain()
    assert site.checks == 1
    assert worker.published == [update.pk]


def test_a_change_that_needs_the_owner_anyway_isnt_checked(site, worker):
    linked(HOURS_25)
    pipeline = feed(on_item_change="ask")
    update = changed(pipeline)
    settle(pipeline, worker)
    assert read(update) == (Status.HELD, Hold.ASK, "")
    assert site.checks == 0


@pytest.mark.parametrize("home", [LINK, ""])
def test_a_new_item_and_a_changed_one_share_a_check_and_an_email(site, worker, home):
    linked(HOURS_25)
    site.home = home
    pipeline = feed()
    updates = [changed(pipeline, n) for n in (1, 2)]
    run = FeedItemRun.objects.create(pipeline=pipeline, item_key="n", raw_item=post(9))
    worker.map(run.pk)
    settle(pipeline, worker)
    run.refresh_from_db()
    states = {run.status, *(read(u)[0] for u in updates)}
    assert states == {"awaiting_signer" if home else "held"}
    assert (site.checks, worker.checks) == (1, 1)
    emails = tasks.send_feed_link_held_email.delay
    assert emails.call_count == (0 if home else 1)


# --- a site or a chain that can't be read ------------------------------------------


def test_an_outage_that_ends_within_the_hour_holds_nothing(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    later(worker, 8)
    assert read(update) == (Status.CHECKING, "", RETRYING)
    assert site.checks == 2  # noqa: PLR2004
    site.status = 200
    later(worker, 8)
    assert read(update) == (PUBLISHES, "", "")
    tasks.send_feed_link_held_email.delay.assert_not_called()


def test_an_outage_of_an_hour_holds_the_update(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    for _ in range(7):
        later(worker, 8)
    assert read(update)[0] == Status.CHECKING
    later(worker, 8)
    assert read(update) == (Status.HELD, Hold.LINK, UNREAD)
    tasks.send_feed_link_held_email.delay.assert_called_once()


def test_when_the_chain_cant_be_read_the_update_waits(site, worker):
    linked(HOURS_25)
    site.chain.side_effect = ChainUnavailableError("down")
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    with pytest.raises(ChainUnavailableError):
        worker.drain()
    assert read(update) == (Status.CHECKING, "", "")
    # The task's own retry finds the chain back.
    site.chain.side_effect = None
    worker.check(FeedLink.objects.get().pk)
    worker.drain()
    assert read(update) == (PUBLISHES, "", "")


# --- a lost worker, and what happens while an update waits ---------------------------


@pytest.mark.parametrize("lost", ["admit", "check"])
def test_a_worker_that_dies_loses_no_update(site, worker, lost):
    linked(HOURS_25)
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    if lost == "check":
        worker.queue.pop(0)()
    worker.queue.clear()
    assert read(update)[0] == Status.CHECKING
    cache.clear()  # Five minutes pass, and the queued check no longer stands.
    later(worker, 8)
    assert read(update) == (PUBLISHES, "", "")


def test_a_worker_whose_update_was_taken_writes_nothing(site, worker, lookup):
    linked(timedelta(hours=1))
    update = sent_before(feed(), status=Status.CHECKING)

    def taken(**_kw):
        FeedItemUpdate.objects.update(queued_at=timezone.now() + timedelta(seconds=1))
        return {"outcome": "none"}

    lookup.side_effect = taken
    admit_update(update.pk)
    assert read(update)[0] == Status.CHECKING
    assert worker.published == []


def test_an_item_that_changes_again_while_it_waits_settles_again(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    update = changed(pipeline, override_head=True)
    settle(pipeline, worker)
    newer = item(title="Fixed twice")
    track_item_changes(pipeline, [(update.run.item_key, newer)], timezone.now())
    assert read(update) == (Status.SETTLING, "", "")
    # Consent to replace the owner's edit was for the text before.
    assert (update.raw_item, update.override_head) == (newer, False)


def test_a_feed_that_goes_back_while_it_waits_closes_the_change(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    was = item(title="As published")
    track_item_changes(pipeline, [(update.run.item_key, was)], timezone.now())
    assert read(update) == (Status.SKIPPED, "", WENT_BACK)


def test_a_feed_turned_off_while_it_waits_publishes_nothing(site, worker):
    linked(None)
    site.status = 503
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    FeedPipeline.objects.update(enabled=False)
    site.status = 200
    later(worker, 8)
    assert read(update) == (Status.FAILED, "", FEED_OFF)
    assert site.checks == 1


def test_turn_on_drops_a_change_that_waited(site, worker):
    linked(HOURS_25)
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    record_turn_on_baseline(pipeline, [])
    assert read(update) == (Status.SKIPPED, "", OFF_AT_TURN_ON)


@pytest.mark.parametrize(
    ("choice", "outcome"),
    [("leave", Status.SKIPPED), ("ask", Status.HELD)],
)
@pytest.mark.parametrize("released", [False, True])
def test_a_new_setting_stops_a_waiting_update_nobody_released(
    site,
    worker,
    choice,
    outcome,
    released,
):
    linked(HOURS_25)
    pipeline = feed()
    update = changed(pipeline, status=Status.HELD, hold_reason=Hold.SHRANK)
    if released:
        publish_held_update(update, by_owner=True)
    else:
        FeedItemUpdate.objects.update(status=Status.SETTLING, hold_reason="")
        settle_updates(pipeline, timezone.now())
    assert read(update)[0] == Status.CHECKING
    FeedPipeline.objects.update(on_item_change=choice)
    worker.drain()
    assert read(update)[0] == (PUBLISHES if released else outcome)


def test_the_owner_may_leave_a_change_that_waits(site, worker):
    linked(HOURS_25)
    pipeline = feed()
    update = changed(pipeline)
    settle_updates(pipeline, timezone.now())
    update.refresh_from_db()
    leave_update(update)
    worker.drain()
    assert read(update)[0] == Status.LEFT


# --- Publish update and Try again ----------------------------------------------------


@pytest.mark.parametrize("home", [LINK, ""])
def test_publish_update_on_a_held_change_is_checked(site, worker, home):
    linked(HOURS_25)
    site.home = home
    update = changed(feed(on_item_change="ask"), status=Status.HELD, hold_reason="ask")
    publish_held_update(update, by_owner=True)
    assert read(update)[0] == Status.CHECKING
    assert site.checks == 0  # Never inside the request.
    worker.drain()
    assert read(update)[0] == (PUBLISHES if home else Status.HELD)
    assert site.checks == 1


def test_try_again_after_a_hold_finds_the_link_put_back(site, worker):
    linked(HOURS_25)
    site.home = ""
    pipeline = feed()
    update = changed(pipeline)
    settle(pipeline, worker)
    site.home = LINK
    later(worker, 8)
    assert read(update) == (Status.HELD, Hold.LINK, GONE)  # It waits to be asked.
    publish_held_update(update, by_owner=True)
    worker.drain()
    assert read(update) == (PUBLISHES, "", "")
    assert site.checks == 2  # noqa: PLR2004


def test_a_try_that_landed_is_recorded_whatever_the_site_says(site, worker, lookup):
    linked(HOURS_25)
    site.home = ""
    update = sent_before(feed())
    lookup.return_value = {"outcome": "sealed", "seedUid": SEED, "head": {}}
    publish_held_update(update, by_owner=True)
    worker.drain()
    assert read(update) == (Status.SEALED, "", "")
    assert lookup.call_args.kwargs["nonce_key"] == f"update:{update.pk}:1"
    assert site.checks == 0


def test_a_try_that_may_still_land_keeps_its_key_through_a_hold(
    site,
    worker,
    compose,
):
    """Its first try could land after the hold: a new key could send it twice."""
    linked(HOURS_25)
    site.home = ""
    pipeline = feed()
    update = sent_before(pipeline)
    publish_held_update(update, by_owner=True)
    worker.drain()
    assert read(update) == (Status.HELD, Hold.LINK, GONE)
    # Nothing closes it as if it were never sent.
    was = item(title="As published")
    track_item_changes(pipeline, [(update.run.item_key, was)], timezone.now())
    record_turn_on_baseline(pipeline, [])
    assert read(update)[0] == Status.HELD

    site.home = LINK
    publish_held_update(update, by_owner=True)
    worker.drain()
    assert read(update) == (PUBLISHES, "", "")
    assert (update.publish_try, update.nonce_from_block) == (1, 7)
    compose.assert_not_called()


def test_a_try_waiting_for_its_check_isnt_left_or_read_again(site, worker):
    linked(HOURS_25)
    pipeline = feed()
    update = sent_before(pipeline)
    publish_held_update(update, by_owner=True)
    newer = [(update.run.item_key, item(title="Fixed twice"))]
    assert track_item_changes(pipeline, newer, timezone.now()) == []
    with pytest.raises(UpdateActionRefusedError):
        leave_update(update)
    assert read(update)[0] == Status.CHECKING


def test_a_chain_that_cant_say_what_landed_leaves_try_again(site, worker, lookup):
    linked(HOURS_25)
    update = sent_before(feed())
    lookup.side_effect = RuntimeError("down")
    publish_held_update(update, by_owner=True)
    worker.drain()
    status, _reason, error = read(update)
    assert status == Status.FAILED
    assert error.startswith("Couldn't check whether this update was published")
    assert update.nonce_from_block == 7  # noqa: PLR2004


# --- whose rule, and when nothing changes --------------------------------------------


def test_a_republished_posts_change_follows_the_feeds_rule(site, worker, migration):
    linked(HOURS_25)
    site.home = ""
    pipeline = feed()
    update = changed(pipeline, migration=migration)
    settle(pipeline, worker)
    assert read(update) == (Status.HELD, Hold.LINK, GONE)


@pytest.mark.parametrize("why", ["flag", "undated", "notice"])
def test_before_the_rule_applies_nothing_is_checked(site, worker, why):
    now = timezone.now()
    dates = {"undated": None, "notice": now + timedelta(days=1)}
    pipeline = feed(link_required_from=dates.get(why, now))
    site.home = ""
    settled = changed(pipeline)
    failed = sent_before(pipeline, n=2)
    on = (
        {"feed-item-updates"}
        if why == "flag"
        else {"feed-item-updates", "feed-link-back"}
    )
    with (
        mock.patch(f"{UPDATES}.feature_on", lambda name, *_: name in on),
        mock.patch.object(feed_links, "feature_on", lambda name, *_: name in on),
    ):
        settle_updates(pipeline, now)
        publish_held_update(failed, by_owner=True)
    assert read(settled)[0] == read(failed)[0] == PUBLISHES
    assert worker.queue == []
    assert site.checks == 0
