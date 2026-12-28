"""``/api/auto-publish/links`` (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.test import Client
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.tests.linked_site import FEED
from permapress_api.auto_publish.tests.linked_site import NO_ANSWER
from permapress_api.auto_publish.tests.linked_site import PUBLICATION
from permapress_api.auto_publish.tests.linked_site import WALLET
from permapress_api.auto_publish.tests.linked_site import Site
from permapress_api.auto_publish.tests.linked_site import serve
from permapress_api.billing.jwt_utils import sign_billing_jwt

pytestmark = pytest.mark.django_db
URL = "/api/auto-publish/links"
BODY = {"feedUrl": FEED, "publicationSeedUid": PUBLICATION}


@pytest.fixture
def site(settings):
    site = Site()
    with serve(site, settings):
        yield site


@pytest.fixture(autouse=True)
def premium():
    where = "permapress_api.auto_publish.feed_link_views.wallet_is_premium"
    with mock.patch(where, return_value=True) as patched:
        yield patched


def client(wallet: str = WALLET) -> Client:
    return Client(headers={"authorization": f"Bearer {sign_billing_jwt(wallet)}"})


def make(body: dict | None = None, wallet: str = WALLET):
    return client(wallet).post(URL, body or BODY, content_type="application/json")


def test_opening_a_feeds_link_names_its_site_and_gives_a_phrase(site):
    site.authors = ["Ana", "Bob"]
    got = make()
    assert got.status_code == 200  # noqa: PLR2004
    body = got.json()
    assert body["site"] == "mag.test"
    assert body["state"] == "not_checked"
    assert body["passed"] is False
    assert body["namesMany"] is True
    assert body["phrase"].startswith("permapress-")
    assert body["phraseExpiresAt"]
    # The feed's site is known now, so opening the page again reads nothing.
    site.feed_error = NO_ANSWER
    again = make()
    assert again.json() == body
    assert FeedLink.objects.count() == 1


@pytest.mark.parametrize(
    "body",
    [
        {"publicationSeedUid": PUBLICATION},
        {"feedUrl": "ftp://mag.test/x", "publicationSeedUid": PUBLICATION},
        {"feedUrl": FEED},
        {"feedUrl": FEED, "publicationSeedUid": "local-draft"},
    ],
)
def test_a_body_without_a_feed_or_a_published_publication_is_a_400(site, body):
    assert make(body).status_code == 400  # noqa: PLR2004


def test_a_feed_that_cant_be_read_is_a_502(site):
    site.feed_error = NO_ANSWER
    got = make()
    assert got.status_code == 502  # noqa: PLR2004
    assert got.json() == {"error": "Couldn't read the feed: it couldn't be reached."}
    assert not FeedLink.objects.exists()


def test_who_may_ask(site, settings, premium):
    link_id = make().json()["id"]
    assert client().get(f"{URL}/{link_id}").status_code == 200  # noqa: PLR2004
    other = client("0x" + "99" * 20)
    assert other.get(f"{URL}/{link_id}").status_code == 404  # noqa: PLR2004
    assert other.post(f"{URL}/{link_id}/check").status_code == 404  # noqa: PLR2004
    assert Client().get(f"{URL}/{link_id}").status_code == 401  # noqa: PLR2004
    premium.return_value = False
    assert client().get(f"{URL}/{link_id}").status_code == 403  # noqa: PLR2004
    settings.PERMAPRESS_ENV = "production"
    assert client().get(f"{URL}/{link_id}").status_code == 404  # noqa: PLR2004


def test_check_queues_one_check_at_a_time(site, django_capture_on_commit_callbacks):
    link_id = make().json()["id"]
    where = "permapress_api.auto_publish.tasks.check_feed_link.delay"
    with mock.patch(where) as delay, django_capture_on_commit_callbacks(execute=True):
        got = client().post(f"{URL}/{link_id}/check")
        assert got.status_code == 202  # noqa: PLR2004
        assert got.json()["state"] == "checking"
        assert client().post(f"{URL}/{link_id}/check").status_code == 409  # noqa: PLR2004
    delay.assert_called_once_with(link_id, asked=True)

    feed_links.run_check(link_id, asked=True)
    assert client().get(f"{URL}/{link_id}").json()["state"] == "passed"
    assert client().post(f"{URL}/{link_id}/check").status_code == 202  # noqa: PLR2004


def test_a_check_that_died_doesnt_block_the_next(site):
    link_id = make().json()["id"]
    ago = timezone.now() - timedelta(minutes=4)
    FeedLink.objects.update(check_started_at=ago)
    assert client().get(f"{URL}/{link_id}").json()["state"] == "not_checked"
    assert client().post(f"{URL}/{link_id}/check").status_code == 202  # noqa: PLR2004
