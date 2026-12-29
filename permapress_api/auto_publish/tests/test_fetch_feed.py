"""fetch_feed_xml reads through feed-ingest, and its callers say what went wrong."""

from __future__ import annotations

import json
import uuid
from unittest import mock

import httpx
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.feed_links import FeedUnreadError
from permapress_api.auto_publish.feed_links import read_feed
from permapress_api.auto_publish.ingest_client import NOT_A_FEED
from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.ingest_client import fetch_feed_xml
from permapress_api.auto_publish.ingest_client import parse_feed_xml
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import check_now
from permapress_api.auto_publish.services import dry_run_pipeline_item
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.views import _baseline_or_refuse
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

FEED_URL = "https://example.com/rss.xml"
WALLET = "0x" + "ab" * 20


@pytest.fixture
def sidecar(settings):
    """Answer feed-ingest's side; `answer` is the reply, `parsed` /parse's own when it
    has one, `requests` what was sent."""
    settings.FEED_INGEST_URL = "http://feed-ingest:1986"
    state = mock.Mock(
        answer=httpx.Response(200, json={"xml": "<rss/>"}),
        parsed=None,
        requests=[],
    )

    def handle(request: httpx.Request) -> httpx.Response:
        state.requests.append(request)
        if state.parsed is not None and request.url.path == "/parse":
            return state.parsed
        return state.answer

    real = httpx.Client
    with mock.patch.object(
        ingest_client.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    ):
        yield state


def test_the_feed_host_is_only_named_in_the_body(sidecar) -> None:
    assert fetch_feed_xml(FEED_URL) == "<rss/>"
    (request,) = sidecar.requests
    assert str(request.url) == "http://feed-ingest:1986/fetch-feed"
    assert json.loads(request.content) == {"url": FEED_URL}


@pytest.mark.parametrize("code", [400, 413])
def test_a_refusal_carries_its_reason(sidecar, code: int) -> None:
    sidecar.answer = httpx.Response(code, json={"error": "URL host is not allowed"})
    with pytest.raises(FetchRefusedError, match="URL host is not allowed"):
        fetch_feed_xml("http://10.0.0.1/")


def test_the_feeds_own_status_is_kept(sidecar) -> None:
    sidecar.answer = httpx.Response(502, json={"error": "x", "upstreamStatus": 404})
    with pytest.raises(httpx.HTTPStatusError) as err:
        fetch_feed_xml(FEED_URL)
    assert err.value.response.status_code == status.HTTP_404_NOT_FOUND
    assert str(err.value) == "The feed answered 404"


@pytest.mark.parametrize(
    ("answer", "error"),
    [
        (httpx.Response(504, json={"error": "x"}), httpx.ReadTimeout),
        (httpx.Response(502, json={"error": "fetch failed"}), httpx.TransportError),
        (httpx.Response(500, text="oops"), httpx.TransportError),
        (httpx.Response(200, json={}), TypeError),
    ],
)
def test_other_failures(sidecar, answer: httpx.Response, error: type) -> None:
    sidecar.answer = answer
    with pytest.raises(error) as err:
        fetch_feed_xml(FEED_URL)
    assert "feed-ingest:1986" not in str(err.value)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.Response(400, json={"error": "Invalid url"}), "Invalid url"),
        (httpx.Response(502, json={"upstreamStatus": 503}), "it answered 503"),
        (httpx.Response(504, json={}), "it didn't answer in time"),
        (httpx.Response(502, json={}), "it couldn't be reached"),
    ],
)
def test_turn_on_says_why(sidecar, answer: httpx.Response, reason: str) -> None:
    sidecar.answer = answer
    keys, refused = _baseline_or_refuse(FEED_URL)
    assert keys is None
    assert refused is not None
    assert refused.data["error"].startswith(f"Couldn't read the feed: {reason}.")


# feed-ingest's answers to a body that isn't a feed, and to an empty one.
NOT_FEEDS = [
    httpx.Response(422, json={"error": "Not a feed"}),
    httpx.Response(400, json={"error": "Missing xml"}),
]


@pytest.mark.parametrize("parsed", NOT_FEEDS)
@pytest.mark.parametrize("parse", [parse_feed_xml, ingest_client.parse_feed])
def test_a_body_that_is_not_a_feed_says_so(sidecar, parse, parsed) -> None:
    sidecar.parsed = parsed
    with pytest.raises(ingest_client.NotAFeedError) as err:
        parse("<html>")
    assert str(err.value) == NOT_A_FEED


@pytest.mark.parametrize("parsed", NOT_FEEDS)
def test_turn_on_says_the_address_is_not_a_feed(sidecar, parsed) -> None:
    sidecar.parsed = parsed
    _, refused = _baseline_or_refuse(FEED_URL)
    assert refused is not None
    assert refused.data["error"].startswith(
        "Couldn't read the feed: it isn't a feed we can read.",
    )


def test_feed_ingests_own_failure_is_not_blamed_on_the_feed(sidecar) -> None:
    sidecar.parsed = httpx.Response(500, json={"error": "boom"})
    with pytest.raises(httpx.TransportError) as err:
        parse_feed_xml("<rss/>")
    assert str(err.value) == "PermaPress couldn't read the feed just now."
    _, refused = _baseline_or_refuse(FEED_URL)
    assert refused is not None
    assert "500" not in refused.data["error"]


def _pipeline(**fields) -> FeedPipeline:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_not_a_feed_test",
        stripe_subscription_id="sub_not_a_feed_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid="0x" + "a2" * 32,
        feed_url=FEED_URL,
        mapping_document={"version": 1, "mappings": []},
        **fields,
    )


@pytest.mark.django_db
@pytest.mark.parametrize("parsed", NOT_FEEDS)
def test_a_poll_keeps_the_sentence(sidecar, parsed) -> None:
    sidecar.parsed = parsed
    pipeline = _pipeline(enabled=True)
    assert check_now(pipeline) == 0
    pipeline.refresh_from_db()
    assert pipeline.last_error == NOT_A_FEED


@pytest.mark.django_db
def test_a_poll_still_says_the_site_answered_500(sidecar) -> None:
    sidecar.answer = httpx.Response(502, json={"upstreamStatus": 500})
    pipeline = _pipeline(enabled=True)
    assert check_now(pipeline) == 0
    pipeline.refresh_from_db()
    assert pipeline.last_error == "The feed answered 500"


@pytest.mark.django_db
@pytest.mark.parametrize("parsed", NOT_FEEDS)
def test_run_test_on_one_item_keeps_the_sentence(sidecar, parsed) -> None:
    sidecar.parsed = parsed
    run, assessment = dry_run_pipeline_item(_pipeline(), fetcher=Fetcher(budget_s=25))
    assert run is not None
    assert run.error == NOT_A_FEED
    assert assessment.reason == NOT_A_FEED


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("parsed", "sentence"),
    [
        *((answer, NOT_A_FEED) for answer in NOT_FEEDS),
        (httpx.Response(200, json={}), NOT_A_FEED),
        (
            httpx.Response(500, json={"error": "boom"}),
            "PermaPress couldn't read the feed just now.",
        ),
    ],
)
def test_run_test_on_several_items_says_why(sidecar, parsed, sentence) -> None:
    sidecar.parsed = parsed
    pipeline = _pipeline()
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    res = client.post(
        f"/api/auto-publish/pipelines/{pipeline.pk}/test",
        {"itemIndex": 0, "testId": str(uuid.uuid4())},
        format="json",
    )
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json() == {"error": f"Failed to fetch feed: {sentence}"}


@pytest.mark.parametrize("parsed", NOT_FEEDS)
def test_the_link_check_says_the_address_is_not_a_feed(sidecar, parsed) -> None:
    sidecar.parsed = parsed
    with pytest.raises(FeedUnreadError, match=r"^it isn't a feed we can read$"):
        read_feed(FeedLink(feed_url=FEED_URL), Fetcher(budget_s=25))


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("answer", "code", "body"),
    [
        (
            httpx.Response(200, json={"xml": "<rss><title>Hi</title></rss>"}),
            200,
            {"xml": "<rss><title>Hi</title></rss>", "channelTitle": "Hi"},
        ),
        (
            httpx.Response(400, json={"error": "URL host is not allowed"}),
            400,
            {"error": "Failed to fetch feed: URL host is not allowed"},
        ),
        (
            httpx.Response(502, json={"upstreamStatus": 404}),
            502,
            {"error": "Failed to fetch feed: The feed answered 404"},
        ),
    ],
)
def test_preview(sidecar, answer: httpx.Response, code: int, body: dict) -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_fetch_feed_test",
        stripe_subscription_id="sub_fetch_feed_test",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    sidecar.answer = answer
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    res = client.post(
        "/api/auto-publish/preview",
        {"feedUrl": FEED_URL},
        format="json",
    )
    assert res.status_code == code
    assert res.json() == body


@pytest.mark.parametrize(
    ("given", "used"),
    [(None, 30.0), (4.5, 4.5), (60, 30.0)],
)
@pytest.mark.parametrize(
    ("read", "answer"),
    [(fetch_feed_xml, {"xml": "<rss/>"}), (parse_feed_xml, {"items": []})],
)
def test_a_callers_limit_only_shortens_the_reads_own(read, answer, given, used):
    response = httpx.Response(
        200,
        json=answer,
        request=httpx.Request("POST", "http://feed-ingest/"),
    )
    with mock.patch(
        "permapress_api.auto_publish.ingest_client.httpx.Client",
    ) as client:
        client.return_value.__enter__.return_value.post.return_value = response
        read("x", timeout=given)
    client.assert_called_once_with(timeout=used)


def test_parse_feed_answers_the_items_the_site_and_the_names(sidecar):
    sidecar.answer = httpx.Response(
        200,
        json={
            "items": [{"title": "A"}],
            "site": {
                "link": None,
                "authors": ["Ana", "Bob"],
                "credits": [["Ana", "Bob"], []],
            },
        },
    )
    feed = ingest_client.parse_feed("<rss/>")
    assert feed.items == [{"title": "A"}]
    assert feed.link == ""
    assert feed.authors == ["Ana", "Bob"]
    assert feed.names_by_item == [["Ana", "Bob"], []]


def test_a_sidecar_that_names_no_site_is_an_error_not_a_feed_with_no_authors(sidecar):
    sidecar.answer = httpx.Response(200, json={"items": []})
    with pytest.raises(TypeError):
        ingest_client.parse_feed("<rss/>")
