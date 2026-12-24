"""Fetch a page's HTML for the SPA's import-from-URL (``GET /api/fetch-text``).

The URL comes from anyone who can reach the API, and this host sits beside Postgres,
Redis and the sidecars, so every connection is checked where it is made: the host is
resolved, every address it resolves to must be public, and the socket opens to the
address that was checked. A redirect opens a new connection and is checked the same
way, and a DNS answer that changes between check and connect has nothing to change.
"""

from __future__ import annotations

import ipaddress
import socket
import time
from typing import TYPE_CHECKING
from typing import Any

import httpcore
import httpx

if TYPE_CHECKING:
    import ssl
    from collections.abc import Iterable

MAX_BYTES = 5 * 1024 * 1024
# Each connect and read waits at most this long, and never past TOTAL_SECONDS from the
# start, redirects included. Name lookups are the exception: getaddrinfo takes no
# timeout, so each hop can add as long as the system resolver waits.
STEP_SECONDS = 10.0
TOTAL_SECONDS = 20.0
MAX_REDIRECTS = 5
USER_AGENT = "PermapressImport/1.0 (+https://permapress.xyz)"


class FetchTextError(Exception):
    """A fetch the view answers with ``status`` instead of the page."""

    def __init__(self, message: str, status: int, upstream_status: int | None = None):
        super().__init__(message)
        self.status = status
        self.upstream_status = upstream_status


class BlockedAddressError(httpcore.ConnectError):
    """The host resolved to an address this API must not connect to."""


# The same lists as services/feed-ingest/src/ssrf.js; services/feed-ingest/test/
# ssrf-vectors.json holds the addresses both guards are tested against. Hand-listed
# rather than ``ip.is_global``, which passes NAT64 (64:ff9b::/96), 6to4 relays
# (192.88.99.0/24), 192.0.0.9, 192.0.0.10 and 5f00::/16.
#
# IPv4 ranges that are not globally routable (IANA special-purpose registry), plus
# multicast and the reserved 240/4.
_NON_PUBLIC_V4 = tuple(
    ipaddress.IPv4Network(net)
    for net in (
        "0.0.0.0/8",
        "10.0.0.0/8",
        "100.64.0.0/10",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "172.16.0.0/12",
        "192.0.0.0/24",
        "192.0.2.0/24",
        "192.88.99.0/24",
        "192.168.0.0/16",
        "198.18.0.0/15",
        "198.51.100.0/24",
        "203.0.113.0/24",
        "224.0.0.0/4",
        "240.0.0.0/4",
    )
)
# Only 2000::/3 is global unicast. Inside it: IETF protocol assignments (Teredo among
# them), documentation, and 6to4, which embeds an IPv4 address.
_GLOBAL_V6 = ipaddress.IPv6Network("2000::/3")
_NON_PUBLIC_V6 = tuple(
    ipaddress.IPv6Network(net) for net in ("2001::/23", "2001:db8::/32", "2002::/16")
)


def is_public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """True when ``ip`` is globally routable. An IPv4-mapped IPv6 address is judged
    as the IPv4 address it carries."""
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if isinstance(ip, ipaddress.IPv4Address):
        return not any(ip in net for net in _NON_PUBLIC_V4)
    return ip in _GLOBAL_V6 and not any(ip in net for net in _NON_PUBLIC_V6)


def resolve_public(host: str, port: int) -> list[str]:
    """Every address ``host`` resolves to, or BlockedAddressError if any isn't public.

    All of them, not the first: a name that answers with one public and one private
    address would otherwise get through on a retry.
    """
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        msg = f"Could not resolve {host}"
        raise httpcore.ConnectError(msg) from exc
    addresses: list[str] = []
    for info in infos:
        address = str(info[4][0]).split("%", 1)[0]
        if not is_public_address(ipaddress.ip_address(address)):
            msg = "URL host is not allowed"
            raise BlockedAddressError(msg)
        if address not in addresses:
            addresses.append(address)
    return addresses


def _time_left(
    deadline: float,
    timeout: float | None,
    expired: type[httpcore.TimeoutException],
) -> float:
    """``timeout`` cut to what is left before ``deadline``, or raise ``expired``."""
    left = deadline - time.monotonic()
    if left <= 0:
        raise expired
    return left if timeout is None else min(timeout, left)


class _DeadlineStream(httpcore.NetworkStream):
    """A connection whose every wait also ends at ``deadline``."""

    def __init__(self, stream: httpcore.NetworkStream, deadline: float) -> None:
        self._stream = stream
        self._deadline = deadline

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        left = _time_left(self._deadline, timeout, httpcore.ReadTimeout)
        return self._stream.read(max_bytes, left)

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        left = _time_left(self._deadline, timeout, httpcore.WriteTimeout)
        self._stream.write(buffer, left)

    def close(self) -> None:
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        left = _time_left(self._deadline, timeout, httpcore.ConnectTimeout)
        stream = self._stream.start_tls(ssl_context, server_hostname, left)
        return _DeadlineStream(stream, self._deadline)

    def get_extra_info(self, info: str) -> Any:
        return self._stream.get_extra_info(info)


class _PublicOnlyBackend(httpcore.SyncBackend):
    def __init__(self, deadline: float) -> None:
        super().__init__()
        self._deadline = deadline

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Iterable[httpcore.SOCKET_OPTION] | None = None,
    ) -> httpcore.NetworkStream:
        last: Exception | None = None
        for address in resolve_public(host, port):
            try:
                # TLS still verifies and sends SNI for the URL's host: httpcore takes
                # the server name from the request's origin, not from this address.
                stream = super().connect_tcp(
                    address,
                    port,
                    timeout=_time_left(
                        self._deadline,
                        timeout,
                        httpcore.ConnectTimeout,
                    ),
                    local_address=local_address,
                    socket_options=socket_options,
                )
            except httpcore.ConnectError as exc:
                last = exc
            else:
                return _DeadlineStream(stream, self._deadline)
        raise last or httpcore.ConnectError(f"Could not connect to {host}")


class _PublicOnlyTransport(httpx.HTTPTransport):
    def __init__(self, deadline: float) -> None:
        super().__init__(trust_env=False)
        self._pool = httpcore.ConnectionPool(
            ssl_context=httpx.create_ssl_context(trust_env=False),
            network_backend=_PublicOnlyBackend(deadline),
        )


def _client(deadline: float) -> httpx.Client:
    return httpx.Client(
        transport=_PublicOnlyTransport(deadline),
        timeout=httpx.Timeout(STEP_SECONDS),
        follow_redirects=True,
        max_redirects=MAX_REDIRECTS,
        trust_env=False,
        headers={
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "User-Agent": USER_AGENT,
        },
    )


def _read_text(res: httpx.Response) -> str:
    declared = res.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > MAX_BYTES:
        msg = "Page exceeds size limit"
        raise FetchTextError(msg, 413)
    # Decoded bytes, so a compressed body counts at the size it inflates to.
    body = bytearray()
    for chunk in res.iter_bytes():
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            msg = "Page exceeds size limit"
            raise FetchTextError(msg, 413)
    # The charset the response names, else UTF-8.
    return body.decode(res.encoding or "utf-8", errors="replace")


def fetch_text(url: str) -> str:
    """The page at ``url`` as text. Raises FetchTextError with the status to answer."""
    deadline = time.monotonic() + TOTAL_SECONDS
    try:
        with _client(deadline) as client, client.stream("GET", url) as res:
            if not res.is_success:
                msg = f"Upstream fetch failed ({res.status_code})"
                raise FetchTextError(msg, 502, upstream_status=res.status_code)
            return _read_text(res)
    except httpx.ConnectError as exc:
        # httpx re-raises httpcore's error as its own, with ours as the cause.
        if isinstance(exc.__cause__, BlockedAddressError):
            raise FetchTextError(str(exc.__cause__), 400) from exc
        msg = f"Upstream fetch failed: {exc}"
        raise FetchTextError(msg, 502) from exc
    except httpx.UnsupportedProtocol as exc:
        msg = "Only http(s) URLs are allowed"
        raise FetchTextError(msg, 400) from exc
    except httpx.TooManyRedirects as exc:
        msg = "Too many redirects"
        raise FetchTextError(msg, 502) from exc
    except httpx.TimeoutException as exc:
        msg = "Page fetch timed out"
        raise FetchTextError(msg, 504) from exc
    except httpx.HTTPError as exc:
        msg = f"Upstream fetch failed: {exc}"
        raise FetchTextError(msg, 502) from exc
