"""``check_site`` as an Auto-publish feed calls it (permapress 0345)."""

from __future__ import annotations

from unittest import mock

import pytest

from permapress_api.auto_publish.site_migration import linkback
from permapress_api.auto_publish.site_migration.linkback import LinkSubject
from permapress_api.auto_publish.site_migration.linkback import check_site
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.handles.chain import Target

WALLET = "0x" + "ab" * 20
PUBLICATION = "0x" + "b2" * 32
IDENTITY = "0x" + "a1" * 32
ROOT = "https://mag.test/"
ANA = "https://mag.test/author/ana/"
ME = "https://permapress.xyz/identities/ada-a1a1"
LINK = f'<a href="{ME}">Me</a>'

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _permapress(settings):
    settings.PERMAPRESS_SITE_HOSTS = ["permapress.xyz"]
    target = Target(seed_uid=IDENTITY, schema="identity")
    with mock.patch.object(linkback, "check_target", return_value=target):
        yield


def me(status: int = 200) -> Page:
    head = f'<meta name="permapress:seed-uid" content="{IDENTITY}">'
    return Page(f"<html><head>{head}</head><body></body></html>", status=status)


def subject(**fields) -> LinkSubject:
    return LinkSubject(
        **{
            "wallet": WALLET,
            "publication": PUBLICATION,
            "scope": ROOT,
            "posts": [],
            **fields,
        },
    )


def test_given_posts_stand_in_for_the_sites_own_feed(feed_parser):
    feed = "https://mag.test/feed/"
    home = f'<link rel="alternate" type="application/rss+xml" href="{feed}">'
    f = FakeFetcher(pages={ROOT: home, ME: me(), feed: "<rss/>"})
    assert not check_site(subject(), f).passed
    assert feed not in f.gets
    feed_parser.assert_not_called()

    post = {"link": "https://mag.test/p1", "content:encoded": LINK}
    got = check_site(subject(posts=[post]), f)
    assert got.passed
    assert got.in_post
    assert got.page_url == "https://mag.test/p1"
    assert not got.by_phrase


def test_only_the_five_newest_posts_are_read():
    posts = [{"link": f"https://mag.test/p{n}"} for n in range(6)]
    posts[5]["content"] = LINK
    f = FakeFetcher(pages={ROOT: "", ME: me()})
    assert not check_site(subject(posts=posts), f).passed


def test_the_authors_own_page_counts_and_only_on_the_site():
    f = FakeFetcher(pages={ROOT: "", ANA: LINK, ME: me()})
    got = check_site(subject(own_page=ANA), f)
    assert got.passed
    assert got.page_url == ANA
    assert not got.in_post
    elsewhere = "https://other.test/author/ana/"
    f = FakeFetcher(pages={ROOT: "", elsewhere: LINK, ME: me()})
    assert not check_site(subject(own_page=elsewhere), f).passed


def test_a_pass_by_the_phrase_says_so():
    f = FakeFetcher(pages={ROOT: "<p>permapress-abc</p>"})
    got = check_site(subject(phrase="permapress-abc"), f)
    assert got.passed
    assert got.by_phrase
    assert not got.in_post


@pytest.mark.parametrize(("status", "unread"), [(503, ME), (403, ME), (404, "")])
def test_a_permapress_page_that_wont_open_is_not_a_missing_link(status, unread):
    f = FakeFetcher(pages={ROOT: LINK, ME: me(status)})
    got = check_site(subject(), f)
    assert not got.passed
    assert got.unread_link == unread
