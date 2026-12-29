"""What counts as a feed's link back, and for how long (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.feed_links import own_page_of
from permapress_api.auto_publish.feed_links import site_of
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.auto_publish.tests.linked_site import FEED
from permapress_api.auto_publish.tests.linked_site import LINK
from permapress_api.auto_publish.tests.linked_site import ME
from permapress_api.auto_publish.tests.linked_site import NO_ANSWER
from permapress_api.auto_publish.tests.linked_site import PUBLICATION
from permapress_api.auto_publish.tests.linked_site import ROOT
from permapress_api.auto_publish.tests.linked_site import WALLET
from permapress_api.auto_publish.tests.linked_site import Site
from permapress_api.auto_publish.tests.linked_site import post
from permapress_api.auto_publish.tests.linked_site import serve
from permapress_api.chain_rpc import ChainUnavailableError

pytestmark = pytest.mark.django_db
State = FeedLink.State
ANA_FEED = "https://mag.test/author/ana/feed/"
ANA = "https://mag.test/author/ana/"


@pytest.fixture
def site(settings):
    site = Site()
    with serve(site, settings):
        yield site


def link(feed: str = FEED, **fields) -> FeedLink:
    row = feed_links.link_for(WALLET, PUBLICATION, feed)
    for name, value in fields.items():
        setattr(row, name, value)
    row.save()
    return row


def checked(row: FeedLink, site: Site) -> FeedLink:
    feed_links.check(row, site.fetcher())
    row.refresh_from_db()
    return row


@pytest.mark.parametrize(
    ("channel", "expected"),
    [
        ("https://mag.test/blog", "https://mag.test/blog/"),
        ("https://mag.test/blog/index.html", "https://mag.test/blog/"),
        ("/blog", "https://mag.test/blog/"),
        ("https://mag.test/@ana?source=rss", "https://mag.test/@ana/"),
        ("", ROOT),
        ("mag.test/blog", ROOT),
        ("mailto:ana@mag.test", ROOT),
        ("http://[bad", ROOT),
        ("https://localhost/", ROOT),
    ],
)
def test_the_site_is_the_address_the_feed_gives_or_its_hosts_root(channel, expected):
    assert site_of("https://mag.test/feeds/all.xml", channel) == expected


@pytest.mark.parametrize(
    ("feed", "site", "expected"),
    [
        (ANA_FEED, ROOT, ANA),
        ("https://mag.test/author/ana/feed/atom/", ROOT, ANA),
        ("https://mag.test/author/ana/rss.xml", ROOT, ANA),
        ("https://mag.test/feed/", ROOT, ""),
        ("https://mag.test/feed.xml", ROOT, ""),
        ("https://mag.test/blog/feed/", "https://mag.test/blog/", ""),
        ("https://feeds.test/author/ana/feed", ROOT, ""),
    ],
)
def test_an_authors_own_page_is_the_one_above_the_feed(feed, site, expected):
    assert own_page_of(feed, site) == expected


def test_a_link_on_the_home_page_passes(site):
    row = checked(link(), site)
    assert row.state == State.PASSED
    assert row.site == ROOT
    assert row.found_on == ROOT
    assert row.passed_at
    assert not row.error


def test_the_authors_page_counts_for_that_feed_only(site):
    site.home = ""
    site.pages[ANA] = LINK
    assert checked(link(ANA_FEED), site).state == State.PASSED
    assert checked(link(FEED), site).state == State.NOT_FOUND


@pytest.mark.parametrize(
    ("authors", "state"),
    [
        ([], State.PASSED),
        (["Ana"], State.PASSED),
        (["Ana", " ana "], State.PASSED),
        (["Ana", "Bob"], State.NOT_FOUND),
    ],
)
def test_a_link_in_a_post_counts_only_when_the_feed_names_one_or_none(
    site,
    authors,
    state,
):
    site.home = ""
    site.items = [post(1, LINK)]
    site.authors = authors
    row = checked(link(), site)
    assert row.state == state
    assert row.names_many == (len(authors) == 2 and state == State.NOT_FOUND)  # noqa: PLR2004


def test_the_phrase_follows_the_same_rule(site):
    soon = timezone.now() + timedelta(days=1)
    row = link(phrase="permapress-abc", phrase_expires_at=soon)
    site.authors = ["Ana", "Bob"]
    site.home = ""
    site.items = [post(1, "permapress-abc")]
    assert checked(row, site).state == State.NOT_FOUND
    site.home = "<p>permapress-abc</p>"
    assert checked(row, site).state == State.PASSED


def test_a_post_that_passed_stops_counting_when_the_feed_names_two(site):
    site.home = ""
    site.items = [post(1, LINK)]
    site.pages["https://mag.test/p1"] = LINK
    row = checked(link(), site)
    assert row.found_in_post
    # Read again from its own page, which doesn't say that it is a post.
    row = checked(row, site)
    assert row.found_in_post
    site.authors = ["Ana", "Bob"]
    assert checked(row, site).state == State.NOT_FOUND


def test_the_phrase_must_be_found_in_7_days_and_then_keeps_counting(site):
    now = timezone.now()
    site.home = "<p>permapress-abc</p>"
    late = link(phrase="permapress-abc", phrase_expires_at=now - timedelta(days=1))
    assert checked(late, site).state == State.NOT_FOUND

    late.phrase_expires_at = now + timedelta(days=1)
    late.save()
    row = checked(late, site)
    assert row.state == State.PASSED
    assert row.phrase_found_at

    FeedLink.objects.update(phrase_expires_at=now - timedelta(days=393))
    row.refresh_from_db()
    assert checked(row, site).state == State.PASSED
    feed_links.show_phrase(row, now)
    assert row.phrase == "permapress-abc"


def test_a_phrase_lasts_7_days_and_is_replaced_only_unfound():
    now = timezone.now()
    row = link()
    feed_links.show_phrase(row, now)
    first = row.phrase
    assert row.phrase_expires_at == now + timedelta(days=7)
    feed_links.show_phrase(row, now + timedelta(days=6))
    assert row.phrase == first
    feed_links.show_phrase(row, now + timedelta(days=8))
    assert row.phrase != first


def test_a_pass_covers_only_the_site_the_feed_names(site):
    row = checked(link(), site)
    assert row.passed_at
    site.channel_link = "https://elsewhere.test/"
    row = checked(row, site)
    assert row.site == "https://elsewhere.test/"
    assert row.passed_at is None
    assert row.found_on == ""


def test_http_or_www_is_the_same_site(site):
    row = checked(link(), site)
    site.channel_link = "http://www.mag.test/"
    site.status = 503
    assert checked(row, site).passed_at


def test_an_address_that_redirects_to_a_feed_doesnt_lend_it_its_own_host(site):
    """A feed that names no site belongs to the host that served it."""
    site.channel_link = ""
    site.final_url = "https://victim.test/feed"
    row = checked(link("https://attacker.test/x"), site)
    assert row.site == "https://victim.test/"
    assert row.state != State.PASSED


def test_a_home_page_that_redirects_to_another_site_is_not_a_pass(site):
    site.pages[ROOT] = Page(LINK, final_url="https://parked.test/")
    assert checked(link(), site).state == State.NOT_FOUND


def test_a_site_or_feed_that_cant_be_read_isnt_a_missing_link(site):
    row = checked(link(), site)
    passed_at = row.passed_at
    site.status = 503
    row = checked(row, site)
    assert row.state == State.FAILED
    assert row.passed_at == passed_at
    assert row.missing_since is None
    site.status = 200
    site.feed_error = NO_ANSWER
    row = checked(row, site)
    assert row.state == State.FAILED
    assert row.error == "Couldn't read the feed: it couldn't be reached."


def test_a_permapress_page_that_wont_open_isnt_a_missing_link(site):
    site.pages[ME] = Page(status=503)
    row = checked(link(), site)
    assert row.state == State.FAILED
    assert row.error == feed_links.PAGE_UNREAD
    assert row.missing_since is None


def test_when_the_chain_cant_be_read_the_last_answer_stands(site):
    row = checked(link(), site)
    site.chain.side_effect = ChainUnavailableError("down")
    with pytest.raises(ChainUnavailableError):
        feed_links.check(row, site.fetcher())
    row.refresh_from_db()
    assert row.state == State.PASSED
    shown = feed_links.link_to_dict(row, timezone.now())
    assert shown["state"] == "failed"
    assert shown["error"].startswith("Couldn't read the chain")


@pytest.mark.parametrize(
    ("address", "lands_on"),
    [
        ("https://mag.test/author/bob/feed/?author_name=ana", ""),
        ("https://mag.test/author/bob/feed/", "https://mag.test/feed/?author=2"),
        ("https://mag.test/author/bob/x", "https://mag.test/feed/"),
    ],
)
def test_bobs_page_doesnt_pass_a_feed_that_can_serve_others(site, address, lands_on):
    site.home = ""
    site.authors = ["Ana", "Cy"]
    site.final_url = lands_on
    site.pages = {"https://mag.test/author/bob/": LINK}
    row = feed_links.link_for(WALLET, PUBLICATION, address)
    assert not feed_links.check(row, site.fetcher()).passed
    assert row.own_page == ""


BLOG = "https://mag.test/blog/"


@pytest.mark.parametrize(
    ("names_by_item", "state"),
    [
        ([], State.PASSED),
        ([["Ana"], ["Ana"]], State.PASSED),
        ([["Ana"], ["Ana", "Bob"], [" ana "]], State.PASSED),
        ([["Ana"], ["Bob"]], State.NOT_FOUND),
        ([["Ana", "Bob"], ["Ana"], []], State.NOT_FOUND),
    ],
)
def test_the_page_above_the_feed_counts_only_for_one_shared_author(
    site,
    names_by_item,
    state,
):
    site.home = ""
    site.pages[BLOG] = LINK
    site.names_by_item = names_by_item
    row = checked(link(f"{BLOG}feed/"), site)
    assert row.state == state
    assert row.own_page == (BLOG if state == State.PASSED else "")


def test_a_blog_index_that_passed_stops_counting_when_a_second_writer_joins(site):
    site.home = ""
    site.pages[BLOG] = LINK
    site.names_by_item = [["Ana"]]
    row = checked(link(f"{BLOG}feed/"), site)
    assert row.found_on == BLOG
    site.names_by_item = [["Ana"], ["Bob"]]
    for _ in range(2):
        row = checked(row, site)
        assert row.state == State.NOT_FOUND
    site.home = LINK
    assert checked(row, site).found_on == ROOT


def test_a_feed_reader_that_doesnt_say_who_wrote_what_counts_no_shared_page():
    assert not feed_links.one_author_on_every_item(None)


@pytest.mark.parametrize(("status", "home"), [(503, LINK), (200, "")])
def test_a_slow_check_doesnt_undo_a_pass_made_meanwhile(site, status, home):
    slow = feed_links.link_for(WALLET, PUBLICATION, FEED)
    turn_on = feed_links.link_for(WALLET, PUBLICATION, FEED)
    assert feed_links.check(turn_on, site.fetcher()).passed
    site.status, site.home = status, home
    assert not feed_links.check(slow, site.fetcher()).passed
    turn_on.refresh_from_db()
    assert turn_on.state == slow.state == State.PASSED
    assert turn_on.passed_at


def test_an_unreadable_site_still_counts_as_linked_for_7_days(site):
    row = feed_links.link_for(WALLET, PUBLICATION, FEED)
    feed_links.check(row, site.fetcher())
    site.status = 503
    feed_links.check(row, site.fetcher())
    now = timezone.now()
    said = feed_links.link_to_dict(row, now)
    assert (said["state"], said["passed"]) == ("failed", True)
    assert not feed_links.link_to_dict(row, now + timedelta(days=8))["passed"]
    site.status, site.home = 200, ""
    feed_links.check(row, site.fetcher())
    assert not feed_links.link_to_dict(row, now)["passed"]
