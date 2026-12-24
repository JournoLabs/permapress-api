from __future__ import annotations

import ipaddress
import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import TYPE_CHECKING

import pytest
from django.core.cache import cache
from django.test import override_settings
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import fetch_text as fetch_text_module
from permapress_api.billing.jwt_utils import sign_billing_jwt

if TYPE_CHECKING:
    from collections.abc import Iterator

LOOPBACK = "127.0.0.1"
WALLET = "0x" + "ab" * 20


@pytest.fixture
def api_client() -> APIClient:
    """Signed in: any wallet's billing JWT, no subscription needed."""
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    return client


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    cache.clear()


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path == "/page":
            body = "<html><body>café</body></html>".encode("latin-1")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=iso-8859-1")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/big":
            body = b"x" * 4096
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/to-private":
            self.send_response(302)
            self.send_header("Location", f"http://[::1]:{self.server.server_port}/page")
            self.end_headers()
        elif self.path.startswith("/slow-hop/"):
            # Each hop answers inside STEP_SECONDS; the chain outlasts TOTAL_SECONDS.
            time.sleep(0.2)
            self.send_response(302)
            self.send_header("Location", f"{self.path}x")
            self.send_header("Content-Length", "0")
            # A new connection for every hop.
            self.send_header("Connection", "close")
            self.end_headers()
        elif self.path == "/drip-headers":
            self.wfile.write(b"HTTP/1.1 200 OK\r\n")
            for n in range(20):
                time.sleep(0.1)
                try:
                    self.wfile.write(f"X-{n}: y\r\n".encode())
                except OSError:
                    return
        elif self.path == "/stall":
            time.sleep(1.5)
        else:
            self.send_response(404)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def origin(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """A page server on loopback, with loopback IPv4 (only) counted as public."""
    server = ThreadingHTTPServer((LOOPBACK, 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setattr(
        fetch_text_module,
        "is_public_address",
        lambda ip: str(ip) == LOOPBACK,
    )
    yield f"http://{LOOPBACK}:{server.server_port}"
    server.shutdown()
    server.server_close()


def _answers(*addresses: str):
    def getaddrinfo(host, port, *args, **kwargs):
        return [
            (
                socket.AF_INET6 if ":" in address else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (address, port),
            )
            for address in addresses
        ]

    return getaddrinfo


# Shared with services/feed-ingest/test/ssrf.test.js, so the two guards can't drift.
VECTORS_FILE = (
    Path(__file__).resolve().parents[3] / "services/feed-ingest/test/ssrf-vectors.json"
)
VECTORS = json.loads(VECTORS_FILE.read_text())


@pytest.mark.parametrize(
    ("address", "public"),
    [(a, False) for a in VECTORS["blocked"]] + [(a, True) for a in VECTORS["public"]],
)
def test_is_public_address(address: str, public: bool) -> None:  # noqa: FBT001
    assert fetch_text_module.is_public_address(ipaddress.ip_address(address)) is public


@pytest.mark.parametrize(
    ("url", "resolved"),
    [
        ("http://127.0.0.1/", "127.0.0.1"),
        ("http://localhost:1986/extract", "127.0.0.1"),
        ("http://169.254.169.254/latest/meta-data/", "169.254.169.254"),
        ("http://2130706433/", "127.0.0.1"),
        ("http://[::ffff:10.0.0.1]/", "::ffff:10.0.0.1"),
    ],
)
def test_refuses_private_hosts(
    api_client: APIClient,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    resolved: str,
) -> None:
    # What the resolver returns for each; the test network guard refuses the real call.
    monkeypatch.setattr(socket, "getaddrinfo", _answers(resolved))
    res = api_client.get("/api/fetch-text", {"url": url})
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json() == {"error": "URL host is not allowed"}


def test_refuses_a_name_that_resolves_private(
    api_client: APIClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _answers("10.0.0.5"))
    res = api_client.get("/api/fetch-text", {"url": "http://internal.example.com/"})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_refuses_a_name_with_any_private_answer(
    api_client: APIClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _answers("93.184.215.14", "10.0.0.5"))
    res = api_client.get("/api/fetch-text", {"url": "http://mixed.example.com/"})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.parametrize("url", ["", "ftp://example.com/", "file:///etc/passwd"])
def test_refuses_missing_or_non_http_urls(api_client: APIClient, url: str) -> None:
    res = api_client.get("/api/fetch-text", {"url": url})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_returns_the_page_as_text(api_client: APIClient, origin: str) -> None:
    res = api_client.get("/api/fetch-text", {"url": f"{origin}/page"})
    assert res.status_code == status.HTTP_200_OK
    assert res["Content-Type"] == "text/plain; charset=utf-8"
    assert res["Cache-Control"] == "no-store"
    assert res.content.decode() == "<html><body>café</body></html>"


def test_checks_the_redirect_target(api_client: APIClient, origin: str) -> None:
    res = api_client.get("/api/fetch-text", {"url": f"{origin}/to-private"})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


def test_reports_the_upstream_status(api_client: APIClient, origin: str) -> None:
    res = api_client.get("/api/fetch-text", {"url": f"{origin}/missing"})
    assert res.status_code == status.HTTP_502_BAD_GATEWAY
    assert res.json()["upstreamStatus"] == status.HTTP_404_NOT_FOUND


def test_stops_at_the_size_limit(
    api_client: APIClient,
    origin: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(fetch_text_module, "MAX_BYTES", 1024)
    res = api_client.get("/api/fetch-text", {"url": f"{origin}/big"})
    assert res.status_code == status.HTTP_413_REQUEST_ENTITY_TOO_LARGE


@pytest.mark.parametrize("path", ["/slow-hop/", "/drip-headers", "/stall"])
def test_the_total_bound_holds_before_the_body(
    api_client: APIClient,
    origin: str,
    monkeypatch: pytest.MonkeyPatch,
    path: str,
) -> None:
    monkeypatch.setattr(fetch_text_module, "STEP_SECONDS", 10.0)
    monkeypatch.setattr(fetch_text_module, "TOTAL_SECONDS", 0.5)
    started = time.monotonic()
    res = api_client.get("/api/fetch-text", {"url": f"{origin}{path}"})
    elapsed = time.monotonic() - started
    assert res.status_code == status.HTTP_504_GATEWAY_TIMEOUT
    assert res.json() == {"error": "Page fetch timed out"}
    assert elapsed < 0.9  # noqa: PLR2004


def test_a_connect_gets_only_the_time_left(monkeypatch: pytest.MonkeyPatch) -> None:
    given: list[float] = []

    def connect(address, timeout=None, source_address=None):
        given.append(timeout)
        raise TimeoutError

    monkeypatch.setattr(socket, "getaddrinfo", _answers("93.184.215.14"))
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(fetch_text_module, "TOTAL_SECONDS", 2.0)
    with pytest.raises(fetch_text_module.FetchTextError) as exc:
        fetch_text_module.fetch_text("http://slow.example.com/")
    assert exc.value.status == status.HTTP_504_GATEWAY_TIMEOUT
    assert len(given) == 1
    assert 0 < given[0] <= 2.0  # noqa: PLR2004


def test_a_lookup_that_outlasts_the_bound_opens_no_connection(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    answers = _answers("93.184.215.14")

    def slow(*args, **kwargs):
        time.sleep(0.2)
        return answers(*args, **kwargs)

    def connect(*args, **kwargs):
        pytest.fail("connected after the time ran out")

    monkeypatch.setattr(socket, "getaddrinfo", slow)
    monkeypatch.setattr(socket, "create_connection", connect)
    monkeypatch.setattr(fetch_text_module, "TOTAL_SECONDS", 0.1)
    with pytest.raises(fetch_text_module.FetchTextError) as exc:
        fetch_text_module.fetch_text("http://slow.example.com/")
    assert exc.value.status == status.HTTP_504_GATEWAY_TIMEOUT


def test_refuses_a_request_without_a_session() -> None:
    res = APIClient().get("/api/fetch-text", {"url": "https://example.com/"})
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert res.json() == {"error": "Unauthorized"}


def test_refuses_an_invalid_session() -> None:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION="Bearer not-a-jwt")
    res = client.get("/api/fetch-text", {"url": "https://example.com/"})
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert res.json() == {"error": "Invalid token"}


@override_settings(FETCH_TEXT_THROTTLE_RATE="2/minute")
def test_throttles_per_wallet(
    api_client: APIClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "getaddrinfo", _answers(LOOPBACK))
    for _ in range(2):
        api_client.get("/api/fetch-text", {"url": "http://127.0.0.1/"})
    res = api_client.get("/api/fetch-text", {"url": "http://127.0.0.1/"})
    assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS

    other = APIClient()
    other.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt('0x' + 'cd' * 20)}")
    res = other.get("/api/fetch-text", {"url": "http://127.0.0.1/"})
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@override_settings(FETCH_TEXT_IP_THROTTLE_RATE="2/minute")
def test_throttles_per_ip_as_a_backstop() -> None:
    for _ in range(2):
        APIClient().get("/api/fetch-text", {"url": "https://example.com/"})
    res = APIClient().get("/api/fetch-text", {"url": "https://example.com/"})
    assert res.status_code == status.HTTP_429_TOO_MANY_REQUESTS
