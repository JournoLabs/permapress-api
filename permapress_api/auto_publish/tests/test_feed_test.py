"""Run test over several items: a testId's requests read one copy of the feed."""

from __future__ import annotations

import copy
import uuid
from contextlib import ExitStack
from typing import Any
from unittest import mock

import httpx
import pytest
from django.core.cache import cache
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.tests.conftest import fake_apply
from permapress_api.auto_publish.tests.fake_site import SlowSidecar
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription

pytestmark = pytest.mark.django_db

WALLET = "0x00000000000000000000000000000000000000a1"
MAPPING: dict[str, Any] = {
    "version": 1,
    "sourceKind": "rss",
    "mappings": [
        {"sourceId": "rss-title", "propertyName": "title"},
        {
            "propertyName": "slug",
            "resolve": "derive",
            "derive": {"from": "title", "fallback": True},
        },
        {"sourceId": "rss-content:encoded", "propertyName": "html"},
    ],
}
AUTHORS_EDGE = {
    "sourceId": "rss-creator",
    "propertyName": "authors",
    "resolve": "lookup",
    "lookup": {"entries": []},
}
IMAGE_EDGE = {
    "sourceId": "rss-enclosure",
    "propertyName": "featureImage",
    "resolve": "file",
}
IMAGE = "https://example.com/a.jpg"
SERVICES = "permapress_api.auto_publish.services"


def item(guid: str, title: str, **fields: Any) -> dict[str, Any]:
    return {
        "guid": guid,
        "title": title,
        "content:encoded": f"<p>{title}</p>",
        **fields,
    }


NEW, A, B = item("new", "New"), item("a", "A"), item("b", "B")


class Feed:
    """The two sidecar reads the endpoint makes, and the feed they answer with."""

    def __init__(self, fetch: mock.Mock, parse: mock.Mock) -> None:
        self.fetch = fetch
        self.parse = parse

    def holds(self, *items: dict[str, Any]) -> None:
        self.parse.return_value = list(items)


@pytest.fixture
def feed(sidecar):
    cache.clear()
    with ExitStack() as stack:
        fetch = stack.enter_context(
            mock.patch(
                "permapress_api.auto_publish.feed_test.fetch_feed_xml",
                return_value="<rss/>",
            ),
        )
        parse = stack.enter_context(
            mock.patch(
                "permapress_api.auto_publish.views.parse_feed_xml",
                return_value=[A, B],
            ),
        )
        yield Feed(fetch, parse)
    cache.clear()


def make_pipeline(*edges: dict[str, Any], **fields: Any) -> FeedPipeline:
    document = copy.deepcopy(MAPPING)
    document["mappings"].extend(copy.deepcopy(list(edges)))
    defaults: dict[str, Any] = {
        "wallet_address": WALLET,
        "publication_seed_uid": "0x" + "a2" * 32,
        "feed_url": "https://example.com/rss",
        "mapping_document": document,
    }
    return FeedPipeline.objects.create(**{**defaults, **fields})


@pytest.fixture
def pipeline(db) -> FeedPipeline:
    return make_pipeline()


@pytest.fixture
def api(db) -> APIClient:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    return client


@pytest.fixture
def ask(api):
    """POST /test; a testId is sent unless the caller gives its own."""

    def post(pipeline: FeedPipeline, **body: Any):
        return api.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/test",
            {"testId": str(uuid.uuid4()), "itemIndex": 0, **body},
            format="json",
        )

    return post


def test_five_requests_read_the_feed_once(ask, pipeline, feed):
    feed.holds(*[item(str(n), f"Post {n}") for n in range(5)])
    test_id = str(uuid.uuid4())
    titles = [
        ask(pipeline, testId=test_id, item={"guid": str(n)}, itemIndex=n).json()["bag"][
            "title"
        ]
        for n in range(5)
    ]
    assert titles == [f"Post {n}" for n in range(5)]
    assert feed.fetch.call_count == 1
    assert feed.fetch.call_args.args == ("https://example.com/rss",)


def test_another_test_id_reads_it_again(ask, pipeline, feed):
    ask(pipeline)
    ask(pipeline)
    assert feed.fetch.call_count == 2  # noqa: PLR2004


def test_two_pipelines_never_share_a_copy(ask, pipeline, feed):
    other = make_pipeline(feed_url="https://example.org/rss")
    test_id = str(uuid.uuid4())
    ask(pipeline, testId=test_id)
    ask(other, testId=test_id)
    assert [call.args[0] for call in feed.fetch.call_args_list] == [
        "https://example.com/rss",
        "https://example.org/rss",
    ]


def test_the_saved_feed_is_the_one_read(ask, pipeline, feed):
    ask(pipeline, feedUrl="https://example.net/other")
    feed.fetch.assert_called_once()
    assert feed.fetch.call_args.args == ("https://example.com/rss",)


def test_writes_no_run_and_publishes_nothing(ask, pipeline, feed):
    with mock.patch(
        "permapress_api.auto_publish.tasks.publish_feed_item.delay",
    ) as publish:
        res = ask(pipeline)
    assert res.status_code == status.HTTP_200_OK
    assert set(res.json()) == {
        "outcome",
        "reason",
        "field",
        "unmet",
        "heldAuthor",
        "newStandIns",
        "bag",
        "missing",
    }
    assert not FeedItemRun.objects.exists()
    publish.assert_not_called()


def test_item_is_found_after_the_feed_moved(ask, pipeline, feed):
    feed.holds(NEW, A, B)
    res = ask(pipeline, item={"guid": "b"}, itemIndex=0)
    assert res.json()["bag"]["title"] == "B"


def test_item_is_found_by_link_when_it_has_no_guid(ask, pipeline, feed):
    linked = {**item("", "Linked"), "link": "https://example.com/linked"}
    feed.holds(A, linked)
    res = ask(
        pipeline,
        item={"guid": " ", "link": "https://example.com/linked"},
        itemIndex=0,
    )
    assert res.json()["bag"]["title"] == "Linked"


def test_a_guid_with_no_text_is_passed_over(ask, pipeline, feed):
    # <guid isPermaLink="false"/>: the app holds the parsed element as JSON text.
    guid = {"$": {"isPermaLink": "false"}}
    link = "https://example.com/linked"
    feed.holds(A, {**item("", "Linked"), "guid": guid, "link": link})
    res = ask(
        pipeline,
        item={"guid": '{"$":{"isPermaLink":"false"}}', "link": link},
        itemIndex=0,
    )
    assert res.json()["bag"]["title"] == "Linked"


@pytest.mark.parametrize(
    ("index", "title"),
    [(3, "Second x"), (1, "First x"), (0, "First x"), (9, "First x")],
)
def test_index_settles_items_that_share_a_key(ask, pipeline, feed, index, title):
    feed.holds(A, item("x", "First x"), B, item("x", "Second x"))
    res = ask(pipeline, item={"guid": "x"}, itemIndex=index)
    assert res.json()["bag"]["title"] == title


@pytest.mark.parametrize(
    "body",
    [{}, {"item": {}}, {"item": None}, {"item": {"guid": "", "link": 7}}],
)
def test_index_only_when_the_item_has_no_key(ask, pipeline, feed, body):
    keyless = {"title": "Keyless", "content:encoded": "<p>x</p>"}
    feed.holds(A, B, keyless)
    res = ask(pipeline, itemIndex=2, **body)
    assert res.json()["bag"]["title"] == "Keyless"


@pytest.mark.parametrize(
    "body",
    [{"item": {"guid": "gone"}}, {"itemIndex": 2}, {"itemIndex": -1}],
)
def test_item_gone_fails(ask, pipeline, feed, body):
    res = ask(pipeline, **body)
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {
        "outcome": "fail",
        "reason": "This item isn't in the feed any more.",
        "field": None,
        "unmet": None,
        "heldAuthor": None,
        "newStandIns": [],
        "bag": None,
        "missing": [],
    }


def without_body(raw: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in raw.items() if key != "content:encoded"}


@pytest.mark.parametrize(
    ("raw_item", "expected"),
    [
        (A, {"outcome": "publish", "reason": None, "field": None, "unmet": None}),
        (
            {**A, "creator": "Sam Okafor"},
            {
                "outcome": "hold",
                "reason": "Sam Okafor isn't on the authors list.",
                "field": "authors",
                "heldAuthor": "Sam Okafor",
                "newStandIns": [],
            },
        ),
        (
            without_body(A),
            {
                "outcome": "hold",
                "reason": "Missing html: this item has no content:encoded.",
                "field": "html",
                "heldAuthor": None,
                "newStandIns": [],
                "missing": ["html"],
            },
        ),
        (
            {**A, "category": "Links"},
            {"outcome": "skip", "reason": None, "unmet": [0], "bag": None},
        ),
        (
            {**A, "title": "Breaks"},
            {"outcome": "fail", "reason": "No map.", "bag": None, "missing": []},
        ),
    ],
    ids=["publish", "hold-author", "hold-html", "skip", "fail"],
)
def test_each_outcome(ask, feed, sidecar, raw_item, expected):
    def apply(*, raw_item, mapping_document, targets):
        if raw_item["title"] == "Breaks":
            msg = "No map."
            raise ValueError(msg)
        return fake_apply(
            raw_item=raw_item,
            mapping_document=mapping_document,
            targets=targets,
        )

    sidecar.side_effect = apply
    pipeline = make_pipeline(
        AUTHORS_EDGE,
        publish_when={
            "join": "all",
            "conditions": [{"field": "rss-category", "op": "is-not", "value": "Links"}],
        },
    )
    feed.holds(raw_item)
    res = ask(pipeline, item={"guid": "a"})
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert {key: body[key] for key in expected} == expected


@pytest.fixture
def image_host():
    with (
        mock.patch(f"{SERVICES}.classify_url", return_value={"class": "image"}),
        mock.patch(
            f"{SERVICES}.fetch_remote_file",
            return_value={"base64": "AAAA", "contentType": "image/jpeg"},
        ) as fetch_file,
    ):
        yield fetch_file


def test_file_edges_come_back_as_addresses(ask, feed, image_host):
    feed.holds({**A, "enclosure": IMAGE})
    body = ask(make_pipeline(IMAGE_EDGE)).json()
    image_host.assert_called_once()
    assert image_host.call_args.args == (IMAGE,)
    assert body["outcome"] == "publish"
    assert body["bag"]["featureImage"] == IMAGE
    assert not [v for v in body["bag"].values() if str(v).startswith("data:")]


def test_an_assembled_html_holds_the_address_too(ask, feed, image_host):
    # The archive's feature image falls back to the bag's bytes for a media alias.
    address = "https://example.com/a.jpg?w=1&h=2"
    pipeline = make_pipeline({**IMAGE_EDGE, "sourceId": "rss-mediaThumbnail-0"})
    for edge in pipeline.mapping_document["mappings"]:
        if edge["propertyName"] == "html":
            edge["resolve"] = "assemble"
            edge["assemble"] = {"blocks": ["feature", "body"]}
    pipeline.save()
    feed.holds({**A, "media:thumbnail": address})
    with mock.patch(
        "permapress_api.auto_publish.derive_assemble.assemble_archive",
        side_effect=lambda *, head, body: f'<img src="{head["featureImage"]}">{body}',
    ) as archive:
        body = ask(pipeline).json()
    assert archive.call_args.kwargs["head"]["featureImage"].startswith("data:")
    assert body["bag"]["featureImage"] == address
    assert body["bag"]["html"] == (
        '<img src="https://example.com/a.jpg?w=1&amp;h=2"><p>A</p>'
    )


def test_an_item_without_the_file_gets_no_address(ask, feed, image_host):
    body = ask(make_pipeline(IMAGE_EDGE)).json()
    assert body["outcome"] == "publish"
    assert "featureImage" not in body["bag"]


def test_without_a_test_id_the_bytes_stay(api, feed, image_host):
    pipeline = make_pipeline(IMAGE_EDGE)
    with (
        mock.patch(f"{SERVICES}.fetch_feed_xml", return_value="<rss/>"),
        mock.patch(
            f"{SERVICES}.parse_feed_xml",
            return_value=[{**A, "enclosure": IMAGE}],
        ),
    ):
        body = api.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/test",
            {"itemIndex": 0},
            format="json",
        ).json()
    assert body["bag"]["featureImage"] == "data:image/jpeg;base64,AAAA"
    assert FeedItemRun.objects.count() == 1


def test_unreadable_file_still_fails(ask, feed, image_host):
    image_host.side_effect = httpx.ConnectError("down")
    feed.holds({**A, "enclosure": IMAGE})
    body = ask(make_pipeline(IMAGE_EDGE)).json()
    assert body["outcome"] == "fail"
    assert body["reason"] == "Could not fetch this file."
    assert body["bag"] is None


def test_refused_address_is_400(ask, pipeline, feed):
    feed.fetch.side_effect = FetchRefusedError("URL host is not allowed")
    res = ask(pipeline)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "Failed to fetch feed: URL host is not allowed"}


def http_error(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://example.com/rss")
    return httpx.HTTPStatusError(
        f"The feed answered {code}",
        request=request,
        response=httpx.Response(code, request=request),
    )


@pytest.mark.parametrize(
    ("failure", "sentence"),
    [
        (("fetch", http_error(500)), "The feed answered 500"),
        (
            ("fetch", httpx.ReadTimeout("The feed didn't answer in time")),
            "The feed didn't answer in time",
        ),
        (("fetch", TypeError("feed-ingest returned no xml")), "returned no xml"),
        (("parse", http_error(422)), "a feed we can read."),
        (("parse", TypeError("feed-ingest returned no items")), "a feed we can read."),
    ],
)
def test_unreadable_feed_is_502(ask, pipeline, feed, failure, sentence):
    read, exc = failure
    getattr(feed, read).side_effect = exc
    res = ask(pipeline)
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json()["error"].startswith("Failed to fetch feed: ")
    assert res.json()["error"].endswith(sentence)


def test_a_feed_that_cannot_be_parsed_names_no_internal_address(ask, pipeline, feed):
    request = httpx.Request("POST", "http://feed-ingest:1986/parse")
    feed.parse.side_effect = httpx.HTTPStatusError(
        "Client error '400 Bad Request' for url 'http://feed-ingest:1986/parse'",
        request=request,
        response=httpx.Response(400, request=request),
    )
    res = ask(pipeline)
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json() == {
        "error": "Failed to fetch feed: This address didn't return a feed we can read.",
    }


def test_the_copy_is_kept_ten_minutes(ask, pipeline, feed):
    with mock.patch("permapress_api.auto_publish.feed_test.cache") as stored:
        stored.get.return_value = None
        ask(pipeline)
    assert stored.set.call_args.args[1:] == ("<rss/>", 600)


def test_failed_read_is_not_cached(ask, pipeline, feed):
    test_id = str(uuid.uuid4())
    feed.fetch.side_effect = [http_error(503), "<rss/>"]
    first = ask(pipeline, testId=test_id)
    assert first.status_code == status.HTTP_502_BAD_GATEWAY
    second = ask(pipeline, testId=test_id)
    assert second.status_code == status.HTTP_200_OK
    assert second.json()["outcome"] == "publish"


@pytest.mark.parametrize("test_id", ["nope", "", 7, None, ["x"]])
def test_bad_test_id_is_400(ask, pipeline, feed, test_id):
    res = ask(pipeline, testId=test_id)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "testId must be a UUID"}
    feed.fetch.assert_not_called()


def test_no_feed_address_is_400(ask, feed):
    res = ask(make_pipeline(feed_url=""))
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "This Auto-publish has no feed."}
    feed.fetch.assert_not_called()


# --- the time limit ---------------------------------------------------------

STORY = "https://pages.example.com/story"
PAGE_EDGE = {
    "sourceId": "rss-comments",
    "propertyName": "html",
    "resolve": "extract",
}
OUT_OF_TIME = (
    "Run test ran out of time before it read everything this item needs. "
    "A real publish allows longer. Try again in a minute."
)


def slow_pipeline(job: str, *edges: dict[str, Any]) -> FeedPipeline:
    """A map that reads another page for the body, or a file for the image."""
    if job == "file":
        return make_pipeline(IMAGE_EDGE, *edges)
    pipeline = make_pipeline(PAGE_EDGE, *edges)
    pipeline.mapping_document["mappings"].remove(MAPPING["mappings"][-1])
    pipeline.save()
    return pipeline


@pytest.fixture
def ask_slowly(ask, api, sidecar):
    """Run test against a slow sidecar, with a testId or without one."""

    def post(slow: SlowSidecar, pipeline: FeedPipeline, job: str, test_id: str | None):
        items = [item("a", "A", enclosure=IMAGE, comments=STORY)]
        media_class = "image" if job == "file" else "html"
        fetch = slow.read("feed", "<rss/>")
        parse = slow.read("parse", items)
        with (
            mock.patch("permapress_api.auto_publish.views.Fetcher", slow.fetcher),
            mock.patch("permapress_api.auto_publish.feed_test.fetch_feed_xml", fetch),
            mock.patch("permapress_api.auto_publish.views.parse_feed_xml", parse),
            mock.patch(f"{SERVICES}.fetch_feed_xml", fetch),
            mock.patch(f"{SERVICES}.parse_feed_xml", parse),
            mock.patch(
                f"{SERVICES}.classify_url",
                slow.read("classify", {"class": media_class}),
            ),
            mock.patch(
                f"{SERVICES}.extract_article",
                slow.read("extract", {"html": "<p>Story</p>"}),
            ),
            mock.patch(
                f"{SERVICES}.fetch_remote_file",
                slow.read("file", {"base64": "AAAA", "contentType": "image/jpeg"}),
            ),
        ):
            if test_id:
                return ask(pipeline, testId=test_id)
            return api.post(
                f"/api/auto-publish/pipelines/{pipeline.pk}/test",
                {"itemIndex": 0},
                format="json",
            )

    cache.clear()
    yield post
    cache.clear()


MAP_READS = [
    ("extract", "classify"),
    ("extract", "extract"),
    ("file", "classify"),
    ("file", "file"),
]


@pytest.mark.parametrize("test_id", [None, str(uuid.uuid4())])
@pytest.mark.parametrize("slow_read", ["feed", "parse"])
def test_a_feed_past_the_limit_is_503_and_no_run(ask_slowly, slow_read, test_id):
    slow = SlowSidecar(**{slow_read: 80})
    start = slow.now
    res = ask_slowly(slow, slow_pipeline("file"), "file", test_id)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res.content
    assert res.json() == {
        "error": "PermaPress couldn't read example.com just now. "
        "Try again in a minute.",
    }
    assert slow.now - start == REQUEST_BUDGET_S
    assert not FeedItemRun.objects.exists()


@pytest.mark.parametrize("held", [False, True])
@pytest.mark.parametrize(("job", "slow_read"), MAP_READS)
def test_a_map_read_past_the_limit_is_503_and_no_run(ask_slowly, job, slow_read, held):
    slow = SlowSidecar(feed=10, **{slow_read: 80})
    start = slow.now
    pipeline = slow_pipeline(job, *([AUTHORS_EDGE] if held else []))
    res = ask_slowly(slow, pipeline, job, None)
    host = "example.com" if job == "file" else "pages.example.com"
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE, res.content
    assert res.json() == {
        "error": f"PermaPress couldn't read {host} just now. Try again in a minute.",
    }
    assert slow.now - start == REQUEST_BUDGET_S
    assert not FeedItemRun.objects.exists()


@pytest.mark.parametrize(("job", "slow_read"), MAP_READS)
def test_with_a_test_id_only_the_slow_item_fails(ask_slowly, job, slow_read):
    slow = SlowSidecar(feed=10, **{slow_read: 80})
    start = slow.now
    res = ask_slowly(slow, slow_pipeline(job), job, str(uuid.uuid4()))
    assert res.status_code == status.HTTP_200_OK, res.content
    assert (res.json()["outcome"], res.json()["reason"]) == ("fail", OUT_OF_TIME)
    assert res.json()["bag"] is None
    assert slow.now - start == REQUEST_BUDGET_S
    assert not FeedItemRun.objects.exists()


def test_with_a_test_id_a_slow_item_with_an_unknown_author_is_held(ask_slowly):
    # Ingest holds on the author before it reads anything, however slow the file is.
    pipeline = slow_pipeline("file", AUTHORS_EDGE)
    slow = SlowSidecar(file=80)
    items = item("a", "A", enclosure=IMAGE, creator="Ada Fake")
    with mock.patch(f"{__name__}.item", return_value=items):
        body = ask_slowly(slow, pipeline, "file", str(uuid.uuid4())).json()
    assert (body["outcome"], body["heldAuthor"]) == ("hold", "Ada Fake")


def test_a_retry_with_the_same_test_id_has_the_whole_limit_for_the_item(ask_slowly):
    pipeline, test_id = slow_pipeline("file"), str(uuid.uuid4())
    first = ask_slowly(SlowSidecar(feed=20, file=15), pipeline, "file", test_id)
    assert first.json()["outcome"] == "fail"
    slow = SlowSidecar(feed=20, file=15)
    assert ask_slowly(slow, pipeline, "file", test_id).json()["outcome"] == "publish"
    assert "feed" not in slow.timeouts


@pytest.mark.parametrize("test_id", [None, str(uuid.uuid4())])
@pytest.mark.parametrize("job", ["extract", "file"])
def test_each_read_gets_what_the_ones_before_left(ask_slowly, job, test_id):
    slow = SlowSidecar(feed=10, parse=1, classify=4, extract=5, file=5)
    res = ask_slowly(slow, slow_pipeline(job), job, test_id)
    assert res.status_code == status.HTTP_200_OK, res.content
    assert res.json()["outcome"] == "publish", res.json()
    assert slow.timeouts == {"feed": 25, "parse": 15, "classify": 14, job: 10}
