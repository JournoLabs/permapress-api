"""Tests may not reach a host that isn't loopback or in tests/network_allowlist.json.

The guard wraps ``socket.getaddrinfo`` (by name) and ``socket.socket.connect`` (by
address), so requests, httpx, urllib and redis-py are all covered. A blocked call raises
``NetworkBlockedError``, and the test fails even if the code under test, or a fixture in
setup or teardown, catches it.
libpq connects outside Python's socket module, so Postgres is not affected.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
from pathlib import Path

import pytest

# The local stack points this at a bundle that exists only after `just up`. Without
# it, httpx.Client() raises before it connects, so code that catches the error hides
# an unmocked request from the guard below.
os.environ.pop("SSL_CERT_FILE", None)

ALLOWLIST = Path(__file__).parent / "tests" / "network_allowlist.json"


class NetworkBlockedError(RuntimeError):
    pass


def _load_allowlist() -> list[str]:
    entries = json.loads(ALLOWLIST.read_text())["hosts"]
    for entry in entries:
        if not entry.get("host") or not entry.get("reason"):
            msg = f"{ALLOWLIST}: every entry needs a host and a reason"
            raise ValueError(msg)
    return [entry["host"].lower() for entry in entries]


_allowed_hosts = _load_allowlist()
# Addresses that an allowed name resolved to, so connect() can let them through.
_allowed_addresses: set[str] = set()
_blocked: list[str] = []

_getaddrinfo = socket.getaddrinfo
_connect = socket.socket.connect
_connect_ex = socket.socket.connect_ex


def _is_loopback(host: str) -> bool:
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _is_allowed(host: str) -> bool:
    host = host.lower().strip("[]")
    if _is_loopback(host) or host in _allowed_addresses:
        return True
    return any(
        host.endswith(a[1:]) if a.startswith("*.") else host == a
        for a in _allowed_hosts
    )


def _block(target: str) -> NetworkBlockedError:
    _blocked.append(target)
    allowlist = ALLOWLIST.relative_to(Path(__file__).parent)
    return NetworkBlockedError(
        f"Blocked network request to {target} in a test. Mock it, or add the host "
        f"to {allowlist} with a reason.",
    )


def _guarded_getaddrinfo(host, port, *args, **kwargs):
    if host is not None:
        name = host.decode() if isinstance(host, bytes) else str(host)
        if not _is_allowed(name):
            target = f"{name}:{port}"
            raise _block(target)
        result = _getaddrinfo(host, port, *args, **kwargs)
        _allowed_addresses.update(str(info[4][0]) for info in result)
        return result
    return _getaddrinfo(host, port, *args, **kwargs)


def _check_address(sock: socket.socket, address) -> None:
    if sock.family not in (socket.AF_INET, socket.AF_INET6):
        return
    if not _is_allowed(str(address[0])):
        target = f"{address[0]}:{address[1]}"
        raise _block(target)


def _guarded_connect(self, address):
    _check_address(self, address)
    return _connect(self, address)


def _guarded_connect_ex(self, address):
    _check_address(self, address)
    return _connect_ex(self, address)


socket.getaddrinfo = _guarded_getaddrinfo
socket.socket.connect = _guarded_connect
socket.socket.connect_ex = _guarded_connect_ex


def _check_phase():
    try:
        result = yield
    except BaseException:
        # The phase already fails, or skips the test; don't report it in the next one.
        _blocked.clear()
        raise
    # Reached only when the phase passed, so a block its code caught still fails it.
    if _blocked:
        blocked = ", ".join(_blocked)
        _blocked.clear()
        pytest.fail(f"Test tried to reach the network: {blocked}", pytrace=False)
    return result


# Outermost, so a block in another plugin's hook counts too.
@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_setup(item):
    _blocked.clear()
    return (yield from _check_phase())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_call(item):
    return (yield from _check_phase())


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_teardown(item):
    return (yield from _check_phase())
