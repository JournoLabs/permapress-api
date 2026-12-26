"""fetch_remote_file asks feed-ingest for a file up to a size."""

from __future__ import annotations

import json
from unittest import mock

import httpx
import pytest

from permapress_api.auto_publish import ingest_client
from permapress_api.auto_publish.ingest_client import MAX_REMOTE_FILE_BYTES
from permapress_api.auto_publish.ingest_client import fetch_remote_file

FILE_URL = "https://example.com/clip.mp3"
FACTS = {"contentType": "audio/mpeg", "finalUrl": FILE_URL, "byteLength": 20}


@pytest.fixture
def sidecar(settings):
    """Answer feed-ingest's side; `answer` is the reply, `sent` the bodies it got."""
    settings.FEED_INGEST_URL = "http://feed-ingest:1986"
    state = mock.Mock(answer={**FACTS, "base64": "AAAA"}, sent=[])

    def handle(request: httpx.Request) -> httpx.Response:
        state.sent.append(json.loads(request.content))
        return httpx.Response(200, json=state.answer)

    real = httpx.Client
    with mock.patch.object(
        ingest_client.httpx,
        "Client",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    ):
        yield state


@pytest.mark.parametrize(
    ("asked", "sent"),
    [
        (10, 10),
        (None, MAX_REMOTE_FILE_BYTES),
        (MAX_REMOTE_FILE_BYTES + 1, MAX_REMOTE_FILE_BYTES),
    ],
)
def test_the_limit_is_sent_and_never_past_the_cap(sidecar, asked, sent) -> None:
    assert fetch_remote_file(FILE_URL, max_bytes=asked) == sidecar.answer
    assert sidecar.sent == [{"url": FILE_URL, "maxBytes": sent}]


def test_a_file_over_the_limit_comes_back_as_its_size_and_type(sidecar) -> None:
    sidecar.answer = FACTS
    assert fetch_remote_file(FILE_URL, max_bytes=10) == FACTS


def test_an_answer_with_no_bytes_for_a_file_within_the_limit_is_an_error(
    sidecar,
) -> None:
    sidecar.answer = FACTS
    with pytest.raises(TypeError):
        fetch_remote_file(FILE_URL, max_bytes=20)
