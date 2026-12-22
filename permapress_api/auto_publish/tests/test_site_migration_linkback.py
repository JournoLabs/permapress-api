from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone

from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.site_migration import linkback
from permapress_api.auto_publish.site_migration.linkback import check_link
from permapress_api.auto_publish.site_migration.linkback import issue_phrase
from permapress_api.auto_publish.site_migration.linkback import seed_uid_from_page
from permapress_api.auto_publish.tasks import check_migration_link
from permapress_api.auto_publish.tests.conftest import MIGRATION_PUBLICATION
from permapress_api.auto_publish.tests.conftest import MIGRATION_WALLET
from permapress_api.auto_publish.tests.fake_site import FakeFetcher
from permapress_api.auto_publish.tests.fake_site import Page
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.handles.chain import NOT_YOURS
from permapress_api.handles.chain import Target
from permapress_api.handles.chain import TargetRefusedError
from permapress_api.handles.models import Handle

ROOT = "https://ghost.test/"
ABOUT = "https://ghost.test/about/"
IDENTITY = "0x" + "a1" * 32
OTHER_PUBLICATION = "0x" + "c3" * 32
SOMEONE_ELSE = "0x" + "d4" * 32

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _site_hosts(settings):
    settings.PERMAPRESS_SITE_HOSTS = ["permapress.xyz", "www.permapress.xyz"]


@pytest.fixture
def chain():
    """check_target: the wallet's identity and its two publications pass."""
    known = {
        IDENTITY: "identity",
        MIGRATION_PUBLICATION: "publication",
        OTHER_PUBLICATION: "publication",
    }

    def check(wallet, uid):
        assert wallet == MIGRATION_WALLET
        if uid in known:
            return Target(seed_uid=uid, schema=known[uid])
        raise TargetRefusedError(NOT_YOURS)

    with mock.patch.object(linkback, "check_target", side_effect=check) as patched:
        yield patched


def html(body: str = "", head: str = "") -> str:
    return f"<html><head>{head}</head><body>{body}</body></html>"


def pp_page(uid: str) -> str:
    return html(head=f'<meta name="permapress:seed-uid" content="{uid}">')


def site(about_body: str = "", root_body: str = "", **pages) -> FakeFetcher:
    nav = '<nav><a href="/">Home</a></nav>'
    return FakeFetcher(
        pages={
            ROOT: html(nav + root_body),
            ABOUT: html(about_body),
            **pages,
        },
    )


def test_seed_uid_from_page():
    assert seed_uid_from_page(pp_page(IDENTITY)) == IDENTITY
    assert seed_uid_from_page(pp_page(IDENTITY.upper().replace("0X", "0x"))) == IDENTITY
    assert seed_uid_from_page(pp_page("0x1234")) is None
    assert seed_uid_from_page(html()) is None


def test_issue_phrase_sets_a_seven_day_phrase(migration):
    now = timezone.now()
    phrase = issue_phrase(migration, now)
    assert phrase.startswith("permapress-")
    assert len(phrase) == len("permapress-") + 12
    assert phrase == phrase.lower()
    assert migration.linkback_phrase == phrase
    assert migration.linkback_phrase_expires_at == now + timedelta(days=7)
    assert issue_phrase(migration, now) != phrase


def test_a_link_to_the_wallets_identity_on_the_about_page_passes(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    f = site(
        about_body=f'<a href="{link}">Me on PermaPress</a>',
        **{link: pp_page(IDENTITY)},
    )
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == ABOUT
    assert ROOT in got.pages
    assert ABOUT in got.pages


def test_a_link_to_the_migrations_publication_passes(migration, chain):
    link = "https://www.permapress.xyz/the-ledger"
    f = site(
        root_body=f'<a href="{link}">x</a>',
        **{link: pp_page(MIGRATION_PUBLICATION)},
    )
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == ROOT


def test_a_handle_link_resolves_through_the_handles_table(migration, chain):
    Handle.objects.create(
        handle="ada",
        wallet_address=MIGRATION_WALLET,
        seed_uid=IDENTITY,
        schema="identity",
    )
    f = site(about_body='<a href="https://permapress.xyz/@ada">@ada</a>')
    got = check_link(migration, f)
    assert got.passed
    assert not [u for u in f.gets if "permapress.xyz" in u]


def test_a_handle_to_the_migrations_publication_passes(migration, chain):
    Handle.objects.create(
        handle="ledger",
        wallet_address=MIGRATION_WALLET,
        seed_uid=MIGRATION_PUBLICATION,
        schema="publication",
    )
    f = site(about_body='<a href="https://permapress.xyz/@Ledger/">x</a>')
    assert check_link(migration, f).passed


def test_a_retired_or_other_wallets_handle_does_not_count(migration, chain):
    Handle.objects.create(
        handle="ada",
        wallet_address=MIGRATION_WALLET,
        seed_uid=IDENTITY,
        schema="identity",
        retired_at=timezone.now(),
    )
    Handle.objects.create(
        handle="bob",
        wallet_address="0x00000000000000000000000000000000000000e5",
        seed_uid=SOMEONE_ELSE,
        schema="identity",
    )
    Handle.objects.create(
        handle="other",
        wallet_address=MIGRATION_WALLET,
        seed_uid=OTHER_PUBLICATION,
        schema="publication",
    )
    f = site(
        about_body=(
            '<a href="https://permapress.xyz/@ada">a</a>'
            '<a href="https://permapress.xyz/@bob">b</a>'
            '<a href="https://permapress.xyz/@other">c</a>'
        ),
    )
    assert not check_link(migration, f).passed


def test_a_link_to_another_wallets_page_does_not_pass(migration, chain):
    link = "https://permapress.xyz/identities/bob-d4d4"
    f = site(about_body=f'<a href="{link}">x</a>', **{link: pp_page(SOMEONE_ELSE)})
    got = check_link(migration, f)
    assert not got.passed
    assert link in f.gets


def test_a_link_to_another_publication_of_the_wallet_does_not_pass(migration, chain):
    link = "https://permapress.xyz/other-pub"
    f = site(about_body=f'<a href="{link}">x</a>', **{link: pp_page(OTHER_PUBLICATION)})
    assert not check_link(migration, f).passed


def test_a_permapress_link_that_redirects_off_permapress_does_not_count(
    migration,
    chain,
):
    link = "https://permapress.xyz/go"
    f = site(
        about_body=f'<a href="{link}">x</a>',
        **{link: Page(pp_page(IDENTITY), final_url="https://evil.test/me")},
    )
    assert not check_link(migration, f).passed


def test_a_page_without_the_seed_uid_meta_does_not_count(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    f = site(about_body=f'<a href="{link}">x</a>', **{link: html("Ada")})
    assert not check_link(migration, f).passed
    chain.assert_not_called()


def test_a_nav_link_named_about_is_read(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    who = "https://ghost.test/who-we-are/"
    f = FakeFetcher(
        pages={
            ROOT: html('<nav><a href="/who-we-are/"> About </a></nav>'),
            who: html(f'<a href="{link}">x</a>'),
            link: pp_page(IDENTITY),
        },
    )
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == who


def test_about_is_read_once_whichever_spelling_answers(migration, chain):
    f = site()
    f.pages["https://ghost.test/about"] = html("about")
    check_link(migration, f)
    assert f.gets.count("https://ghost.test/about") == 1
    assert ABOUT not in f.gets


def test_at_most_ten_permapress_links_are_followed(migration, chain):
    many = "".join(f'<a href="https://permapress.xyz/p{i}">x</a>' for i in range(15))
    f = site(about_body=many)
    assert not check_link(migration, f).passed
    assert len([u for u in f.gets if "permapress.xyz" in u]) == 10  # noqa: PLR2004


def test_the_phrase_on_the_about_page_passes(migration, chain):
    phrase = issue_phrase(migration, timezone.now())
    migration.save()
    f = site(about_body=f"<p>Verifying: {phrase}</p>")
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == ABOUT


def test_the_phrase_in_a_new_post_passes_until_it_expires(migration, chain, settings):
    phrase = issue_phrase(migration, timezone.now())
    migration.save()
    feed = "https://ghost.test/rss/"
    post = "https://ghost.test/a-post/"
    items = [{"link": post, "title": "A post", "content:encoded": "<p>Hello</p>"}]
    f = site(
        **{
            feed: Page("<rss/>", content_type="application/rss+xml"),
            post: html(f"<p>{phrase}</p>"),
        },
    )
    f.pages[ROOT] = html(
        head=f'<link rel="alternate" type="application/rss+xml" href="{feed}">',
    )
    with mock.patch.object(
        linkback.ingest_client,
        "parse_feed_xml",
        return_value=items,
    ):
        got = check_link(migration, f)
        assert got.passed
        assert got.page_url == post

        migration.linkback_phrase_expires_at = timezone.now() - timedelta(seconds=1)
        assert not check_link(migration, f).passed


def test_the_phrase_in_a_feed_items_content_passes(migration, chain):
    phrase = issue_phrase(migration, timezone.now())
    feed = "https://ghost.test/rss/"
    post = "https://ghost.test/a-post/"
    items = [{"link": post, "content:encoded": f"<p>{phrase}</p>"}]
    f = site(**{feed: "<rss/>"})
    f.pages[ROOT] = html(
        head=f'<link rel="alternate" type="application/rss+xml" href="{feed}">',
    )
    with mock.patch.object(
        linkback.ingest_client,
        "parse_feed_xml",
        return_value=items,
    ):
        got = check_link(migration, f)
    assert got.passed
    assert post not in f.gets


def test_a_link_on_another_subdomain_says_nothing_for_this_scope(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    blog = "https://blog.ghost.test/about/"
    f = FakeFetcher(
        pages={
            ROOT: html(f'<nav><a href="{blog}">About</a></nav>'),
            blog: html(f'<a href="{link}">x</a>'),
            link: pp_page(IDENTITY),
        },
    )
    assert not check_link(migration, f).passed
    assert blog not in f.gets


def test_a_root_that_redirects_off_the_scope_counts_for_nothing(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    f = FakeFetcher(
        pages={
            ROOT: Page(
                html(f'<a href="{link}">x</a>'),
                final_url="https://elsewhere.test/",
            ),
            link: pp_page(IDENTITY),
        },
    )
    assert not check_link(migration, f).passed


def test_an_unreadable_root_fails_the_check(migration, chain):
    f = FakeFetcher(pages={ROOT: Page(status=503)})
    got = check_link(migration, f)
    assert not got.passed
    assert got.failed
    assert "ghost.test" in got.reason


def test_chain_unavailable_fails_the_check_without_passing(migration, chain):
    chain.side_effect = ChainUnavailableError("rpc down")
    link = "https://permapress.xyz/identities/ada-a1a1"
    f = site(about_body=f'<a href="{link}">x</a>', **{link: pp_page(IDENTITY)})
    with pytest.raises(ChainUnavailableError):
        check_link(migration, f)

    migration.linkback_state = Migration.LinkbackState.CHECKING
    migration.save()
    with mock.patch.object(linkback, "Fetcher", return_value=f):
        check_migration_link(migration.pk)
    migration.refresh_from_db()
    assert migration.linkback_state == Migration.LinkbackState.FAILED
    assert migration.linkback_error
    assert migration.status == Migration.Status.VERIFYING
    assert migration.verified_at is None


def test_a_miss_is_not_found_and_stays_verifying(migration, chain):
    with mock.patch.object(linkback, "Fetcher", return_value=site()):
        check_migration_link(migration.pk)
    migration.refresh_from_db()
    assert migration.linkback_state == Migration.LinkbackState.NOT_FOUND
    assert migration.status == Migration.Status.VERIFYING
    assert migration.linkback_checked_at is not None
    assert ROOT in migration.linkback_pages


def test_a_pass_starts_discovery(migration, chain):
    link = "https://permapress.xyz/identities/ada-a1a1"
    f = site(about_body=f'<a href="{link}">x</a>', **{link: pp_page(IDENTITY)})
    with (
        mock.patch.object(linkback, "Fetcher", return_value=f),
        mock.patch(
            "permapress_api.auto_publish.tasks.discover_migration.delay",
        ) as delay,
    ):
        check_migration_link(migration.pk)
    migration.refresh_from_db()
    assert migration.linkback_state == Migration.LinkbackState.PASSED
    assert migration.status == Migration.Status.DISCOVERING
    assert migration.verified_by_url == ABOUT
    assert migration.verified_at is not None
    assert migration.discovery_cursor is not None
    delay.assert_called_once_with(migration.pk)


@pytest.mark.parametrize(
    "wrapper",
    [
        '<section id="comments"><p>{}</p></section>',
        '<ol class="comment-list"><li><p>{}</p></li></ol>',
        '<aside class="widget widget_recent_comments"><p>{}</p></aside>',
        '<div id="disqus_thread"><p>{}</p></div>',
    ],
)
def test_the_phrase_in_comments_does_not_count(migration, chain, wrapper):
    phrase = issue_phrase(migration, timezone.now())
    migration.save()
    f = site(about_body=wrapper.format(phrase))
    assert not check_link(migration, f).passed
    # Text after the comments still counts.
    f = site(about_body=wrapper.format("hi") + f"<p>{phrase}</p>")
    assert check_link(migration, f).passed


def test_a_link_in_comments_or_marked_ugc_does_not_count(migration, chain):
    Handle.objects.create(
        handle="ada",
        wallet_address=MIGRATION_WALLET,
        seed_uid=IDENTITY,
        schema="identity",
    )
    link = '<a href="https://permapress.xyz/@ada">@ada</a>'
    in_comments = f'<div class="comments-area"><p>{link}</p></div>'
    assert not check_link(migration, site(about_body=in_comments)).passed
    ugc = '<a rel="nofollow ugc" href="https://permapress.xyz/@ada">@ada</a>'
    assert not check_link(migration, site(about_body=ugc)).passed
    nofollow = '<a rel="nofollow" href="https://permapress.xyz/@ada">@ada</a>'
    assert check_link(migration, site(about_body=nofollow)).passed


def test_a_check_that_runs_out_of_time_fails_with_a_reason(migration, chain):
    from celery.exceptions import SoftTimeLimitExceeded  # noqa: PLC0415

    f = FakeFetcher(fail_on={ROOT: SoftTimeLimitExceeded()})
    migration.linkback_state = Migration.LinkbackState.CHECKING
    migration.save()
    with mock.patch.object(linkback, "Fetcher", return_value=f):
        check_migration_link(migration.pk)
    migration.refresh_from_db()
    assert migration.linkback_state == Migration.LinkbackState.FAILED
    assert "took too long" in migration.linkback_error


def test_a_check_that_errors_fails_with_a_reason(migration, chain):
    f = FakeFetcher(fail_on={ROOT: RuntimeError("feed-ingest is down")})
    with mock.patch.object(linkback, "Fetcher", return_value=f):
        check_migration_link(migration.pk)
    migration.refresh_from_db()
    assert migration.linkback_state == Migration.LinkbackState.FAILED
    assert migration.linkback_error == "The check couldn't finish. Try again."
