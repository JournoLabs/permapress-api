"""The root conftest.py's network guard, loaded for real in a pytest run of its own."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

pytest_plugins = ["pytester"]

ROOT = Path(__file__).parent.parent

# Fixtures and tests that swallow a blocked lookup, as code with its own `except` would.
SWALLOW = """
    import contextlib
    import socket

    import pytest

    def swallow():
        with contextlib.suppress(Exception):
            socket.getaddrinfo("blocked.example.com", 443)
"""


@pytest.fixture
def guarded(pytester: pytest.Pytester):
    """Runs tests under a copy of the root conftest.py, with an allowlist of its own."""
    shutil.copy(ROOT / "conftest.py", pytester.path / "conftest.py")
    allowlist = pytester.mkdir("tests") / "network_allowlist.json"
    host = {"host": "*.allowed.example", "reason": "a wildcard entry"}
    allowlist.write_text(json.dumps({"hosts": [host]}))

    def run(*sources: str) -> pytest.RunResult:
        pytester.makepyfile("\n".join(sources))
        return pytester.runpytest_subprocess("-p", "no:django", "-p", "no:sugar")

    return run


BLOCKED = "*Test tried to reach the network: blocked.example.com:443*"


def test_a_blocked_name_raises(guarded) -> None:
    result = guarded(
        """
        import socket

        import conftest
        import pytest

        def test_name():
            with pytest.raises(conftest.NetworkBlockedError, match="Blocked network"):
                socket.getaddrinfo("blocked.example.com", 443)
            conftest._blocked.clear()

        def test_address():
            with socket.socket() as sock:
                with pytest.raises(conftest.NetworkBlockedError, match="192.0.2.1:443"):
                    sock.connect(("192.0.2.1", 443))
                with pytest.raises(conftest.NetworkBlockedError, match="192.0.2.1:443"):
                    sock.connect_ex(("192.0.2.1", 443))
            conftest._blocked.clear()
        """,
    )
    result.assert_outcomes(passed=2)


def test_loopback_passes(guarded) -> None:
    result = guarded(
        """
        import socket

        def test_loopback():
            with socket.create_server(("127.0.0.1", 0)) as server:
                port = server.getsockname()[1]
                socket.create_connection(("localhost", port)).close()
        """,
    )
    result.assert_outcomes(passed=1)


def test_a_wildcard_entry_lets_its_subdomains_through(guarded) -> None:
    result = guarded(
        """
        import socket

        import conftest
        import pytest

        @pytest.fixture(autouse=True)
        def _fake_dns(monkeypatch):
            answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.7", 443))]
            monkeypatch.setattr(conftest, "_getaddrinfo", lambda *a, **k: answer)

        def test_subdomain_and_the_address_it_resolves_to():
            assert not conftest._is_allowed("192.0.2.7")
            socket.getaddrinfo("api.allowed.example", 443)
            assert conftest._is_allowed("192.0.2.7")

        @pytest.mark.parametrize("host", ["allowed.example", "notallowed.example"])
        def test_other_names(host):
            assert not conftest._is_allowed(host)
        """,
    )
    result.assert_outcomes(passed=3)


def test_a_block_swallowed_in_setup_fails(guarded) -> None:
    result = guarded(
        SWALLOW,
        """
    @pytest.fixture
    def quiet():
        swallow()

    def test_it(quiet):
        pass
        """,
    )
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines([BLOCKED])


def test_a_block_swallowed_in_the_test_fails(guarded) -> None:
    result = guarded(
        SWALLOW,
        """
    def test_it():
        swallow()

    def test_the_next_one_is_not_blamed():
        pass
        """,
    )
    result.assert_outcomes(failed=1, passed=1)
    result.stdout.fnmatch_lines([BLOCKED])


def test_a_block_swallowed_in_teardown_fails(guarded) -> None:
    result = guarded(
        SWALLOW,
        """
    @pytest.fixture
    def quiet():
        yield
        swallow()

    def test_it(quiet):
        pass
        """,
    )
    result.assert_outcomes(passed=1, errors=1)
    result.stdout.fnmatch_lines([BLOCKED])


def test_a_block_that_fails_the_test_is_reported_once(guarded) -> None:
    result = guarded(
        SWALLOW,
        """
    def test_it():
        socket.getaddrinfo("blocked.example.com", 443)
        """,
    )
    result.assert_outcomes(failed=1)
