"""Turn on and Update need the link back (permapress 0345)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.test import Client
from django.utils import timezone

from permapress_api.auto_publish.feed_links import NOTICE
from permapress_api.auto_publish.feed_links import start_notice
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.tests.conftest import REPUBLISH_MAP
from permapress_api.auto_publish.tests.conftest import make_grant
from permapress_api.auto_publish.tests.linked_site import FEED
from permapress_api.auto_publish.tests.linked_site import OTHER_PUBLICATION
from permapress_api.auto_publish.tests.linked_site import PUBLICATION
from permapress_api.auto_publish.tests.linked_site import WALLET
from permapress_api.auto_publish.tests.linked_site import Site
from permapress_api.auto_publish.tests.linked_site import serve
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.users.models import User

pytestmark = pytest.mark.django_db
PIPELINES = "/api/auto-publish/pipelines"
VIEWS = "permapress_api.auto_publish.views"
TASKS = "permapress_api.auto_publish.tasks"
MISSING = {
    "error": "Link mag.test to your PermaPress page first.",
    "code": "link_missing",
}


@pytest.fixture
def site(settings):
    site = Site()
    with serve(site, settings):
        yield site


@pytest.fixture(autouse=True)
def _premium():
    with mock.patch(f"{VIEWS}.wallet_is_premium", return_value=True):
        yield


@pytest.fixture(autouse=True)
def baseline():
    with mock.patch(f"{VIEWS}.feed_items", return_value=[{"guid": "old"}]) as read:
        yield read


def client(token: str | None = None) -> Client:
    token = token or sign_billing_jwt(WALLET)
    return Client(headers={"authorization": f"Bearer {token}"})


def body(**fields) -> dict:
    return {
        "publicationSeedUid": PUBLICATION,
        "feedUrl": FEED,
        "mappingDocument": REPUBLISH_MAP,
        "enabled": True,
        **fields,
    }


def create(**fields):
    return client().post(PIPELINES, body(**fields), content_type="application/json")


def update(pipeline: FeedPipeline, token: str | None = None, **fields):
    return client(token).put(
        f"{PIPELINES}/{pipeline.pk}",
        body(**fields),
        content_type="application/json",
    )


def feed(**fields) -> FeedPipeline:
    return FeedPipeline.objects.create(
        **{
            "wallet_address": WALLET,
            "publication_seed_uid": PUBLICATION,
            "feed_url": FEED,
            "mapping_document": REPUBLISH_MAP,
            **fields,
        },
    )


def test_a_new_feed_turns_on_with_the_link(site):
    got = create()
    assert got.status_code == 201, got.content  # noqa: PLR2004
    assert got.json()["link"]["passed"] is True
    assert got.json()["link"]["requiredFrom"]


def test_a_new_feed_without_the_link_isnt_made(site, baseline):
    site.home = ""
    got = create()
    assert got.status_code == 409  # noqa: PLR2004
    assert got.json() == MISSING
    assert not FeedPipeline.objects.exists()
    # The answer is kept, for the Feed step to show.
    assert FeedLink.objects.get().state == FeedLink.State.NOT_FOUND
    baseline.assert_not_called()


def test_turn_on_checks_every_time_and_before_the_baseline(site, baseline):
    pipeline = feed()
    now = timezone.now()
    update(pipeline)
    assert site.checks == 1
    update(pipeline, enabled=False)
    assert site.checks == 1
    # The pass is seconds old, and Turn on reads the site anyway.
    site.home = ""
    baseline.reset_mock()
    got = update(pipeline)
    assert got.json() == MISSING
    baseline.assert_not_called()
    pipeline.refresh_from_db()
    assert not pipeline.enabled
    assert pipeline.link_required_from
    assert pipeline.link_required_from >= now


@pytest.mark.parametrize(
    ("break_it", "sentence"),
    [
        ("site", "Couldn't read mag.test to check its link. It stayed off."),
        ("chain", "Couldn't read the chain to check the link. It stayed off."),
    ],
)
def test_a_check_that_couldnt_finish_leaves_it_off(site, break_it, sentence):
    if break_it == "site":
        site.status = 503
    else:
        site.chain.side_effect = ChainUnavailableError("down")
    pipeline = feed()
    got = update(pipeline)
    assert got.status_code == 503  # noqa: PLR2004
    assert got.json() == {"error": sentence, "code": "link_unchecked"}
    pipeline.refresh_from_db()
    assert not pipeline.enabled


@pytest.mark.parametrize(
    "change",
    [
        {"feedUrl": "https://mag.test/new.xml"},
        {"publicationSeedUid": OTHER_PUBLICATION},
    ],
)
def test_a_running_feed_changes_its_address_or_publication_only_with_the_link(
    site,
    change,
):
    pipeline = feed(enabled=True, publication_name="Before")
    site.home = ""
    got = update(pipeline, publicationName="After", **change)
    assert got.status_code == 409  # noqa: PLR2004
    pipeline.refresh_from_db()
    assert pipeline.enabled
    assert pipeline.publication_name == "Before"
    assert pipeline.feed_url == FEED
    site.status = 503
    assert update(pipeline, **change).json()["error"].endswith("Nothing was saved.")
    site.home, site.status = Site().home, 200
    assert update(pipeline, **change).status_code == 200  # noqa: PLR2004


def test_other_saves_never_check(site):
    site.home = ""
    on = feed(enabled=True)
    assert update(on, publicationName="New").status_code == 200  # noqa: PLR2004
    off = feed()
    moved = update(off, feedUrl="https://mag.test/new.xml", enabled=False)
    assert moved.status_code == 200  # noqa: PLR2004
    assert create(enabled=False).status_code == 201  # noqa: PLR2004
    assert site.checks == 0


def test_a_repeated_create_doesnt_check_again(site):
    assert create(createKey="k").status_code == 201  # noqa: PLR2004
    site.home = ""
    assert create(createKey="k").status_code == 200  # noqa: PLR2004
    assert site.checks == 1


def test_support_cant_skip_it(site):
    staff = User.objects.create_user(username="s", password="x", is_staff=True)  # noqa: S106
    SupportAccess.objects.create(wallet_address=WALLET, enabled=True, can_turn_on=True)
    make_grant(WALLET, expires_at=timezone.now() + timedelta(days=30))
    site.home = ""
    token = sign_support_token(staff_user_id=staff.pk, wallet=WALLET)
    assert update(feed(), token).json() == MISSING


def test_a_save_keeps_the_date_the_poll_set_meanwhile(site):
    pipeline = feed(enabled=True)
    at = timezone.now() + timedelta(days=30)

    def poll(*_args, **_kwargs):
        FeedPipeline.objects.filter(pk=pipeline.pk).update(link_required_from=at)

    where = f"{VIEWS}.mapping_changed"
    with mock.patch(where, side_effect=lambda *_a: poll()):
        update(pipeline)
    pipeline.refresh_from_db()
    assert pipeline.link_required_from == at


def test_with_the_flag_off_turn_on_doesnt_check(site, settings):
    settings.PERMAPRESS_ENV = "production"
    site.home = ""
    got = create()
    assert got.status_code == 201  # noqa: PLR2004
    assert got.json()["link"] is None
    assert site.checks == 0


def test_turned_on_with_the_flag_off_it_still_gets_its_30_days(site, settings):
    settings.PERMAPRESS_ENV = "production"
    site.home = ""
    assert create().status_code == 201  # noqa: PLR2004
    pipeline = FeedPipeline.objects.get()
    assert pipeline.link_required_from is None

    settings.PERMAPRESS_ENV = "staging"
    now = timezone.now()
    with mock.patch(f"{TASKS}.send_feed_link_needed_email.delay") as email:
        assert start_notice(now) == 1
    email.assert_called_once()
    pipeline.refresh_from_db()
    assert pipeline.link_required_from == now + NOTICE
