"""What an author reads when feed-ingest fails while an item is mapped.

feed-ingest is answered at the HTTP level, so the text comes from the real client.
"""

from __future__ import annotations

import logging
from unittest import mock

import httpx
import pytest
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.assessment import assess_feed_item
from permapress_api.auto_publish.item_updates import settle_update
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.services import map_run
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

WALLET = "0x00000000000000000000000000000000000000a1"
PUB_UID = "0x" + "a2" * 32
PAGE = "https://saltline.example/library-hours"
ITEM = {"guid": "g1", "title": "Library hours", "body": "<p>Closed.</p>", "link": PAGE}
BAG = {"title": "Library hours", "slug": "library-hours", "html": "<p>Closed.</p>"}
PLAIN = [
    {"sourceId": "rss-title", "propertyName": "title"},
    {"sourceId": "rss-title", "propertyName": "slug"},
    {"sourceId": "rss-body", "propertyName": "html"},
]
ASSEMBLED = [
    *PLAIN[:2],
    {"sourceId": "rss-body", "propertyName": "html", "resolve": "assemble"},
]
EXTRACTED = [
    *PLAIN[:2],
    {"sourceId": "rss-link", "propertyName": "html", "resolve": "extract"},
]
IMAGE = [
    *PLAIN,
    {"sourceId": "rss-link", "propertyName": "featureImage", "resolve": "file"},
]


def _refused(request: httpx.Request) -> httpx.Response:
    msg = "[Errno 111] Connection refused"
    raise httpx.ConnectError(msg, request=request)


def _slow(request: httpx.Request) -> httpx.Response:
    msg = "timed out"
    raise httpx.ReadTimeout(msg, request=request)


# Every way feed-ingest itself can fail a call.
OWN_FAILURES = {
    "500": httpx.Response(500, json={"error": "boom"}),
    "400": httpx.Response(400, json={"error": "Missing rawItem"}),
    "413": httpx.Response(413, json={"error": "larger than 160 MiB"}),
    "not json": httpx.Response(200, text="<html>"),
    "no answer in it": httpx.Response(200, json={}),
    "refused": _refused,
    "slow": _slow,
}


@pytest.fixture
def feed_ingest(settings):
    """Answers by path; a test sets ``answers[path]`` to a response or a function."""
    settings.FEED_INGEST_URL = "http://feed-ingest:1986"
    answers = {
        "/apply": httpx.Response(200, json={"propertyBag": BAG}),
        "/archive": httpx.Response(200, json={"html": "<p>Closed.</p>"}),
        "/classify": httpx.Response(200, json={"class": "html"}),
    }

    def handle(request: httpx.Request) -> httpx.Response:
        answer = answers[request.url.path]
        return answer(request) if callable(answer) else answer

    real = httpx.Client
    with mock.patch.object(
        ingest_client.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    ):
        yield answers


def _pipeline(mappings: list[dict]) -> FeedPipeline:
    return FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid=PUB_UID,
        feed_url="https://saltline.example/rss",
        mapping_document={"version": 1, "sourceKind": "rss", "mappings": mappings},
        enabled=True,
    )


def _new_item(pipeline: FeedPipeline) -> str:
    run = FeedItemRun.objects.create(pipeline=pipeline, item_key="g1", raw_item=ITEM)
    with mock.patch(
        "permapress_api.auto_publish.services.wallet_is_premium",
        return_value=True,
    ):
        map_run(run.pk)
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    return run.error


def _changed_item(pipeline: FeedPipeline) -> str:
    run = FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key="g1",
        raw_item=ITEM,
        property_bag=BAG,
        status=FeedItemRun.Status.SEALED,
    )
    update = FeedItemUpdate.objects.create(run=run, raw_item=ITEM)
    settle_update(update)
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.FAILED
    return update.error


def _run_test(pipeline: FeedPipeline) -> str:
    assessment = assess_feed_item(pipeline, ITEM)
    assert assessment.outcome == "fail"
    return assessment.reason


PATHS = pytest.mark.parametrize("error_of", [_new_item, _changed_item, _run_test])


@PATHS
@pytest.mark.parametrize("failure", OWN_FAILURES)
@pytest.mark.parametrize(
    ("path", "mappings"),
    [("/apply", PLAIN), ("/archive", ASSEMBLED)],
)
def test_feed_ingests_own_failure_is_a_sentence(
    feed_ingest,
    path,
    mappings,
    failure,
    error_of,
) -> None:
    feed_ingest[path] = OWN_FAILURES[failure]
    assert error_of(_pipeline(mappings)) == (
        "PermaPress couldn't shape this item with the map. Try again."
    )


@PATHS
@pytest.mark.parametrize(
    ("path", "mappings", "sentence"),
    [
        ("/classify", EXTRACTED, "Could not extract this URL."),
        ("/extract", EXTRACTED, "Could not extract this URL."),
        ("/classify", IMAGE, "Could not fetch this file."),
        ("/fetch-file", IMAGE, "Could not fetch this file."),
    ],
)
def test_a_page_or_file_that_cannot_be_read_says_which(
    feed_ingest,
    path,
    mappings,
    sentence,
    error_of,
) -> None:
    if path == "/fetch-file":
        feed_ingest["/classify"] = httpx.Response(200, json={"class": "image"})
    feed_ingest[path] = httpx.Response(
        502,
        json={"error": "Upstream fetch failed (404)", "upstreamStatus": 404},
    )
    assert error_of(_pipeline(mappings)) == sentence


@PATHS
@pytest.mark.parametrize(
    ("path", "mappings"),
    [("/apply", PLAIN), ("/archive", ASSEMBLED), ("/extract", EXTRACTED)],
)
def test_the_log_keeps_the_full_error(
    feed_ingest,
    caplog,
    path,
    mappings,
    error_of,
) -> None:
    feed_ingest[path] = httpx.Response(500, json={"error": "boom"})
    with caplog.at_level(logging.INFO):
        error_of(_pipeline(mappings))
    # The error itself, not httpx's line for the request.
    assert f"for url 'http://feed-ingest:1986{path}'" in caplog.text


def test_the_map_sample_names_no_internal_address(feed_ingest) -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_mapping_errors",
        stripe_subscription_id="sub_mapping_errors",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    feed_ingest["/classify"] = httpx.Response(500, json={"error": "boom"})
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    res = client.post("/api/auto-publish/resolve", {"url": PAGE}, format="json")
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["error"] == "Could not tell what this URL is."
