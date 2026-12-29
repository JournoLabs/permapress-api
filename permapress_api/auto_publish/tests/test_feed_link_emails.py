"""The link-back emails, and the 30 days for feeds already on (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.core import mail
from django.test import Client
from django.utils import dateformat
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import NotificationPreference
from permapress_api.auto_publish.notifications import FEED_LINK
from permapress_api.auto_publish.notifications import set_preference
from permapress_api.auto_publish.run_claims import claim_mapping
from permapress_api.auto_publish.tests.linked_site import FEED
from permapress_api.auto_publish.tests.linked_site import PUBLICATION
from permapress_api.auto_publish.tests.linked_site import WALLET
from permapress_api.testers.models import Tester

pytestmark = pytest.mark.django_db
State = FeedLink.State
DAY = timedelta(days=1)


@pytest.fixture(autouse=True)
def address(settings):
    settings.PERMAPRESS_ENV = "staging"
    where = "permapress_api.billing.services.customer_email"
    with (
        mock.patch(where, return_value="ana@example.com") as to,
        mock.patch.object(
            tasks.send_feed_link_held_email,
            "delay",
            tasks.send_feed_link_held_email,
        ),
        mock.patch.object(
            tasks.send_feed_link_needed_email,
            "delay",
            tasks.send_feed_link_needed_email,
        ),
        mock.patch.object(tasks.poll_feed_pipeline, "apply_async"),
    ):
        yield to


def feed(**fields) -> FeedPipeline:
    return FeedPipeline.objects.create(
        **{
            "wallet_address": WALLET,
            "publication_seed_uid": PUBLICATION,
            "publication_name": "Salt & Pepper",
            "feed_url": FEED,
            "enabled": True,
            **fields,
        },
    )


@pytest.fixture
def on():
    return feed(link_required_from=timezone.now() - DAY)


def answer(state: str, **fields) -> FeedLink:
    """The link as a check left it."""
    row = feed_links.link_for(WALLET, PUBLICATION, FEED)
    row.site, row.state, row.checked_at = "https://mag.test/", state, timezone.now()
    for name, value in fields.items():
        setattr(row, name, value)
    row.save()
    return row


def hold(pipeline: FeedPipeline, n: int = 1) -> FeedItemRun:
    run = FeedItemRun.objects.create(pipeline=pipeline, item_key=f"p{n}")
    claim = claim_mapping(run.pk)
    assert claim
    assert not feed_links.admit(run, claim, checked=True)
    assert run.status == FeedItemRun.Status.HELD
    return run


GONE = {"passed_at": timezone.now() - 2 * DAY, "missing_since": timezone.now()}


def test_the_first_hold_sends_one_email_until_the_next_pass(on):
    answer(State.NOT_FOUND, **GONE)
    for n in range(11):
        hold(on, n)
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ["ana@example.com"]
    assert message.subject == "Items from mag.test are held"
    assert "mag.test no longer links to your PermaPress page." in message.body
    assert "Put the link back, then try the held items again" in message.body
    # A changed item alone can be what is held (0269).
    assert "Items in this feed wait until it does" in message.body
    assert "New items" not in message.body
    assert f"/auto-publish/{on.pk}" in message.body
    assert "List-Unsubscribe" in message.extra_headers

    answer(State.PASSED, hold_emailed_at=None)
    answer(State.NOT_FOUND, **GONE)
    hold(on, 20)
    assert len(mail.outbox) == 2  # noqa: PLR2004


@pytest.mark.parametrize(
    ("state", "sentence", "after"),
    [
        (State.NOT_FOUND, "mag.test doesn't link to", "Add the link, then"),
        (State.FAILED, "Couldn't read mag.test to check", "can read the site, try"),
    ],
)
def test_the_email_says_why(on, state, sentence, after):
    answer(state)
    hold(on)
    assert sentence in mail.outbox[0].body
    assert after in mail.outbox[0].body


def test_turned_off_sends_none_and_owes_none(on):
    set_preference(WALLET, FEED_LINK, enabled=False)
    answer(State.NOT_FOUND, **GONE)
    hold(on, 1)
    set_preference(WALLET, FEED_LINK, enabled=True)
    hold(on, 2)
    assert mail.outbox == []


def test_no_address_sends_none(on, address):
    address.return_value = None
    answer(State.NOT_FOUND, **GONE)
    hold(on)
    assert mail.outbox == []


def test_unsubscribe_turns_off_this_kind_only(on):
    answer(State.NOT_FOUND, **GONE)
    hold(on)
    row = NotificationPreference.objects.get(kind=FEED_LINK)
    link = f"/notifications/off/{row.unsubscribe_token}"
    got = Client().get(link)
    Client().post(link)
    assert "items are held because their site" in got.content.decode()
    off = NotificationPreference.objects.filter(enabled=False)
    assert list(off.values_list("kind", flat=True)) == [FEED_LINK]


# --- feeds already on -------------------------------------------------------------


def test_feeds_already_on_get_30_days_and_one_email_naming_each():
    feeds = [feed(feed_url=f"https://mag.test/{n}.xml") for n in range(3)]
    off = feed(enabled=False)
    before = timezone.now()
    tasks.poll_all_feed_pipelines()
    tasks.poll_all_feed_pipelines()
    for pipeline in (*feeds, off):
        pipeline.refresh_from_db()
    dates = {p.link_required_from for p in feeds}
    assert len(dates) == 1
    date = dates.pop()
    assert date
    assert before + 30 * DAY <= date <= timezone.now() + 30 * DAY
    assert off.link_required_from is None

    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    by = dateformat.format(date, "j M Y")
    assert message.subject == f"Link your site to PermaPress by {by}"
    assert "new items in these feeds are held" in " ".join(message.body.split())
    for n in range(3):
        assert f"- Salt & Pepper · mag.test/{n}.xml" in message.body

    assert not feed_links.gated(feeds[0], before + 29 * DAY)
    assert feed_links.gated(feeds[0], before + 31 * DAY)


def test_one_feed_is_named_as_one():
    feed()
    tasks.poll_all_feed_pipelines()
    assert "new items in this feed are held" in " ".join(mail.outbox[0].body.split())


def test_a_feed_turned_on_since_is_left_alone(on):
    at = on.link_required_from
    tasks.poll_all_feed_pipelines()
    on.refresh_from_db()
    assert on.link_required_from == at
    assert mail.outbox == []


def test_where_the_flag_is_for_testers_only_their_feeds_are_dated(monkeypatch):
    flags = {"feed-link-back": {"on": [], "testers": ["staging"], "decision": "0345"}}
    monkeypatch.setattr("permapress_api.features._flags", lambda: flags)
    theirs, other = feed(), feed(wallet_address="0x" + "99" * 20)
    Tester.objects.create(wallet_address=WALLET, features=["feed-link-back"])
    tasks.poll_all_feed_pipelines()
    theirs.refresh_from_db()
    other.refresh_from_db()
    assert theirs.link_required_from
    assert other.link_required_from is None


def test_with_the_flag_off_nothing_is_dated(settings):
    settings.PERMAPRESS_ENV = "production"
    pipeline = feed()
    tasks.poll_all_feed_pipelines()
    pipeline.refresh_from_db()
    assert pipeline.link_required_from is None
    assert mail.outbox == []


def test_a_notice_that_fails_doesnt_stop_the_polls():
    feed()
    with mock.patch.object(feed_links, "start_notice", side_effect=RuntimeError):
        assert tasks.poll_all_feed_pipelines() == 1


@pytest.mark.parametrize("breaks", ["queue", "stripe", "smtp"])
def test_a_notice_that_didnt_go_out_is_sent_by_the_next_cycle(breaks):
    pipeline = feed()
    if breaks == "queue":
        failing = mock.patch.object(
            tasks.send_feed_link_needed_email,
            "delay",
            side_effect=OSError,
        )
    elif breaks == "stripe":
        failing = mock.patch(
            "permapress_api.billing.services.customer_email",
            side_effect=OSError,
        )
    else:
        failing = mock.patch(
            "permapress_api.auto_publish.notifications.send_mail",
            side_effect=OSError,
        )
    with failing:
        tasks.poll_all_feed_pipelines()
    pipeline.refresh_from_db()
    date = pipeline.link_required_from
    assert date
    assert mail.outbox == []
    tasks.poll_all_feed_pipelines()
    tasks.poll_all_feed_pipelines()
    pipeline.refresh_from_db()
    assert pipeline.link_required_from == date
    assert len(mail.outbox) == 1
