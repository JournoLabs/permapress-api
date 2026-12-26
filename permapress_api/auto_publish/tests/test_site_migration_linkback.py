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


# --- a link in a recent post (0321) ---

FEED = "https://ghost.test/rss/"
POST = "https://ghost.test/a-post/"
ME = "https://permapress.xyz/identities/ada-a1a1"
MY_LINK = f'<p>I also publish on <a href="{ME}">PermaPress</a>.</p>'


@pytest.fixture
def posts():
    """What feed-ingest /parse answers for the site's feed; tests fill it in."""
    items: list[dict] = []
    with mock.patch.object(
        linkback.ingest_client,
        "parse_feed_xml",
        return_value=items,
    ):
        yield items


def blog(feed: str = FEED, **pages) -> FakeFetcher:
    f = site(**{feed: "<rss/>", ME: pp_page(IDENTITY), **pages})
    f.pages[ROOT] = html(
        head=f'<link rel="alternate" type="application/rss+xml" href="{feed}">',
    )
    return f


def test_a_link_in_a_feed_items_content_passes_without_reading_the_post(
    migration,
    chain,
    posts,
):
    assert not migration.linkback_phrase
    older = "https://ghost.test/older/"
    posts += [
        {"link": POST, "content:encoded": "<p>Hello</p>"},
        {"link": older, "content:encoded": MY_LINK},
    ]
    f = blog(**{POST: html("Hello"), older: html(MY_LINK)})
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == older
    assert POST not in f.gets
    assert older not in f.gets


def test_a_link_only_on_a_posts_page_passes(migration, chain, posts):
    posts.append({"link": POST, "summary": "<p>An excerpt</p>"})
    f = blog(**{POST: html(MY_LINK)})
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == POST
    assert f.gets.count(FEED) == 1
    assert f.gets.count(POST) == 1


@pytest.mark.parametrize("where", ["content", "page"])
@pytest.mark.parametrize(
    "body",
    [
        f'<ol class="comment-list"><li>{MY_LINK}</li></ol>',
        f'<aside class="widget_recent_comments">{MY_LINK}</aside>',
        f'<p><a rel="nofollow ugc" href="{ME}">me</a></p>',
    ],
)
def test_a_readers_link_in_a_post_does_not_count(migration, chain, posts, where, body):
    in_feed = where == "content"
    posts.append({"link": POST, "content:encoded": body if in_feed else ""})
    f = blog(**{POST: html("" if in_feed else body)})
    assert not check_link(migration, f).passed
    assert POST in f.gets
    assert ME not in f.gets


def test_markup_quoted_in_a_feed_items_snippet_is_not_a_link(migration, chain, posts):
    # contentSnippet is content's text: its comment wrappers are gone and quoted
    # markup reads as markup.
    posts.append({"link": POST, "contentSnippet": f'<a href="{ME}">me</a>'})
    assert not check_link(migration, blog(**{POST: html()})).passed


@pytest.mark.parametrize("where", ["content", "page"])
def test_another_wallets_page_linked_in_a_post_does_not_count(
    migration,
    chain,
    posts,
    where,
):
    theirs = "https://permapress.xyz/identities/bob-d4d4"
    body = f'<a href="{theirs}">Bob</a>'
    in_feed = where == "content"
    posts.append({"link": POST, "content:encoded": body if in_feed else ""})
    f = blog(**{POST: html(body), theirs: pp_page(SOMEONE_ELSE)})
    got = check_link(migration, f)
    assert not got.passed
    assert not got.failed
    assert theirs in f.gets


def test_a_post_outside_the_scope_is_not_read_and_does_not_count(
    migration,
    chain,
    posts,
):
    elsewhere = "https://blog.ghost.test/a-post/"
    posts.append({"link": elsewhere, "content:encoded": MY_LINK})
    f = blog(**{elsewhere: html(MY_LINK)})
    assert not check_link(migration, f).passed
    assert elsewhere not in f.gets
    assert ME not in f.gets


def test_only_the_five_newest_posts_are_read(migration, chain, posts):
    urls = [f"https://ghost.test/p{i}/" for i in range(6)]
    posts += [{"link": u} for u in urls]
    f = blog(**{u: html() for u in urls[:5]}, **{urls[5]: html(MY_LINK)})
    assert not check_link(migration, f).passed
    assert [u for u in f.gets if u in urls] == urls[:5]


def test_links_in_posts_share_the_ten_link_limit(migration, chain, posts):
    many = "".join(f'<a href="https://permapress.xyz/p{i}">x</a>' for i in range(8))
    more = "".join(f'<a href="https://permapress.xyz/q{i}">x</a>' for i in range(8))
    posts.append({"link": POST, "content:encoded": many})
    f = blog(**{POST: html(more)})
    assert not check_link(migration, f).passed
    assert len([u for u in f.gets if "permapress.xyz" in u]) == 10  # noqa: PLR2004


@pytest.mark.parametrize(
    "feed",
    [
        "https://ghost.test/comments/feed/",
        "https://ghost.test/?feed=comments-rss2",
        "https://ghost.test/feeds/comments/default",
    ],
)
def test_a_comments_feed_is_not_read(migration, chain, posts, feed):
    # Its items are readers' words with no comment wrapper around them.
    phrase = issue_phrase(migration, timezone.now())
    posts.append({"link": POST, "content:encoded": f"{MY_LINK}<p>{phrase}</p>"})
    f = blog(feed)
    assert not check_link(migration, f).passed
    assert feed not in f.gets


def test_the_posts_feed_is_read_beside_a_comments_feed(migration, chain, posts):
    posts.append({"link": POST, "content:encoded": MY_LINK})
    f = blog()
    tag = '<link rel="alternate" type="application/rss+xml" href="{}">'
    f.pages[ROOT] = html(
        head=tag.format("https://ghost.test/comments/feed/") + tag.format(FEED),
    )
    assert check_link(migration, f).passed


def test_a_page_already_read_is_not_fetched_again(migration, chain, posts):
    posts += [{"link": ABOUT}, {"link": ROOT}, {"link": POST}, {"link": POST}]
    f = blog(**{POST: html()})
    assert not check_link(migration, f).passed
    for url in (ROOT, ABOUT, POST):
        assert f.gets.count(url) == 1


# --- checking again: the page the link was found on ---


def test_the_page_it_was_found_on_is_read_first(migration, chain, posts):
    """A post keeps counting after newer ones push it out of the feed's newest five."""
    migration.verified_by_url = POST
    posts += [{"link": f"https://ghost.test/p{i}/"} for i in range(5)]
    f = blog(**{POST: html(MY_LINK)})
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == POST
    assert f.gets == [POST, ME]


def test_a_link_moved_to_another_page_still_passes(migration, chain, posts):
    migration.verified_by_url = POST
    f = blog(**{POST: html(), ABOUT: html(MY_LINK)})
    got = check_link(migration, f)
    assert got.passed
    assert got.page_url == ABOUT


@pytest.mark.parametrize(
    ("status", "failed"),
    [(404, False), (410, False), (503, True)],
)
def test_a_deleted_post_is_a_miss_and_an_unreadable_one_a_failure(
    migration,
    chain,
    posts,
    status,
    failed,
):
    migration.verified_by_url = POST
    got = check_link(migration, blog(**{POST: Page(status=status)}))
    assert not got.passed
    assert got.failed is failed


@pytest.mark.parametrize("before", ["", POST])
def test_a_site_robots_txt_keeps_us_from_is_named(migration, chain, posts, before):
    migration.verified_by_url = before
    f = blog()
    f.robots = {"ghost.test": "User-agent: PermaPressArchive\nDisallow: /\n"}
    got = check_link(migration, f)
    assert not got.passed
    assert got.failed
    assert got.reason == (
        f"ghost.test's robots.txt doesn't let PermaPress read {before or ROOT}."
    )


def test_a_site_that_answers_an_error_says_which(migration, chain, posts):
    f = blog()
    f.pages[ROOT] = Page(status=503)
    got = check_link(migration, f)
    assert got.failed
    assert got.reason == "Couldn't read ghost.test (503)."
