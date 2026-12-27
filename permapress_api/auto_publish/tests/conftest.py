from __future__ import annotations

import json
from datetime import UTC
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest import mock

import httpx
import pytest
from django.db.models import QuerySet
from eth_abi import encode
from eth_utils import keccak

from permapress_api import chain_rpc
from permapress_api.auto_publish import tasks

CHAIN_BLOCK = 1_000


@pytest.fixture(autouse=True)
def chain_block():
    """Stands in for feed-publish /block, read before a run's first publish."""
    with mock.patch(
        "permapress_api.auto_publish.services.read_block",
        return_value=CHAIN_BLOCK,
    ) as read:
        yield read


@pytest.fixture(autouse=True)
def mapping_sent_at_once(request):
    """Each test runs in a transaction that never commits, so queue_mapping would send
    nothing, and a test that nothing was sent would always pass. A test that captures
    commits gets the real one."""
    if "django_capture_on_commit_callbacks" in request.fixturenames:
        yield
        return

    def send(run) -> None:
        tasks.map_feed_item.delay(run.pk)

    with mock.patch("permapress_api.auto_publish.services.queue_mapping", send):
        yield


# --- a fake chain for keys the owner must remove (0301) ----------------------------

MANAGED = "0x00000000000000000000000000000000000000cc"
SESSION_KEY = "0x00000000000000000000000000000000000000dd"
IS_ACTIVE_SIGNER = keccak(text="isActiveSigner(address)")[:4]


class FakeRpc:
    """Answers eth_getCode and isActiveSigner per address; records every call."""

    def __init__(self) -> None:
        self.code: dict[str, str] = {}
        self.active: dict[tuple[str, str], bool] = {}
        self.calls: list[dict[str, Any]] = []
        self.fail = False

    def post(self, url: str, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.calls.append(json)
        request = httpx.Request("POST", url)
        if self.fail:
            msg = "refused"
            raise httpx.ConnectError(msg, request=request)
        method, params = json["method"], json["params"]
        if method == "eth_getCode":
            result = self.code.get(params[0].lower(), "0x")
        else:
            to, data = params[0]["to"].lower(), bytes.fromhex(params[0]["data"][2:])
            assert data[:4] == IS_ACTIVE_SIGNER
            key = "0x" + data[-20:].hex()
            result = "0x" + encode(["bool"], [self.active.get((to, key), False)]).hex()
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": result},
            request=request,
        )

    def install(
        self,
        managed: str = MANAGED,
        key: str = SESSION_KEY,
        *,
        active: bool = True,
    ) -> None:
        self.code[managed.lower()] = "0x60"
        self.active[(managed.lower(), key.lower())] = active


@pytest.fixture
def fake_rpc(monkeypatch, settings) -> FakeRpc:
    settings.CHAIN_RPC_URL = "https://rpc.example.test"
    fake = FakeRpc()
    monkeypatch.setattr(chain_rpc.httpx, "post", fake.post)
    return fake


# --- Re-publish (archive migration) ------------------------------------------------

MIGRATION_WALLET = "0x00000000000000000000000000000000000000b1"
MIGRATION_PUBLICATION = "0x" + "b2" * 32


@pytest.fixture
def migration(db):
    from permapress_api.auto_publish.models import Migration  # noqa: PLC0415

    return Migration.objects.create(
        wallet_address=MIGRATION_WALLET,
        publication_seed_uid=MIGRATION_PUBLICATION,
        source_url="https://ghost.test/",
        scope="https://ghost.test/",
    )


@pytest.fixture
def row_locks():
    """Each ``select_for_update`` as (model name, no_key), in order.

    Tests run on SQLite, which drops FOR UPDATE from the SQL.
    """
    taken: list[tuple[str, bool]] = []
    real = QuerySet.select_for_update

    def record(self, *args, **kwargs):
        taken.append((self.model.__name__, kwargs.get("no_key", False)))
        return real(self, *args, **kwargs)

    with mock.patch.object(QuerySet, "select_for_update", record):
        yield taken


OTHER_MIGRATION_WALLET = "0x00000000000000000000000000000000000000b3"
OTHER_MIGRATION_PUBLICATION = "0x" + "b4" * 32
FIXTURES = Path(__file__).parent / "fixtures"
SITES = FIXTURES / "sites"
REPUBLISH_MAP = json.loads((FIXTURES / "republish-map.json").read_text())


def load_site(profile: str) -> dict:
    return json.loads((SITES / f"{profile}.json").read_text())


@pytest.fixture
def site_dump(request):
    return load_site(getattr(request, "param", "ghost"))


def make_ready_migration(wallet: str, publication: str, host: str):
    """A Re-publish with its pipeline, ready, with six inspected posts (one undated)."""
    from permapress_api.auto_publish.models import FeedPipeline  # noqa: PLC0415
    from permapress_api.auto_publish.models import Migration  # noqa: PLC0415
    from permapress_api.auto_publish.models import MigrationCandidate  # noqa: PLC0415

    pipeline = FeedPipeline.objects.create(
        wallet_address=wallet,
        publication_seed_uid=publication,
        publication_name="Field Notes",
        feed_url=f"https://{host}/rss/",
        mapping_document=json.loads(json.dumps(REPUBLISH_MAP)),
    )
    m = Migration.objects.create(
        wallet_address=wallet,
        publication_seed_uid=publication,
        pipeline=pipeline,
        source_url=f"https://{host}/",
        scope=f"https://{host}/",
        status=Migration.Status.READY,
        linkback_state=Migration.LinkbackState.PASSED,
        verified_at=datetime(2026, 12, 1, tzinfo=UTC),
        verified_by_url=f"https://{host}/about/",
    )
    for day in range(1, 6):
        MigrationCandidate.objects.create(
            migration=m,
            url=f"https://{host}/post-{day}/",
            canonical_url=f"https://{host}/post-{day}",
            discovered_by=MigrationCandidate.Source.SITEMAP,
            title=f"Post {day}",
            date_published=datetime(2021, 1, day, 9, tzinfo=UTC),
            date_published_raw=f"2021-01-0{day}T09:00:00Z",
            author_names=["Ada Lovelace"],
            word_estimate=100 * day,
            access=MigrationCandidate.Access.PUBLIC,
            state=MigrationCandidate.State.INSPECTED,
            inspected_ms=40,
            inspected_at=datetime(2026, 12, 1, tzinfo=UTC),
        )
    MigrationCandidate.objects.create(
        migration=m,
        url=f"https://{host}/undated/",
        canonical_url=f"https://{host}/undated",
        discovered_by=MigrationCandidate.Source.CRAWL,
        title="Undated",
        author_names=["Ada Lovelace"],
        word_estimate=50,
        access=MigrationCandidate.Access.PUBLIC,
        state=MigrationCandidate.State.INSPECTED,
        inspected_ms=40,
        inspected_at=datetime(2026, 12, 1, tzinfo=UTC),
    )
    return m


@pytest.fixture
def ready_migration(db):
    return make_ready_migration(MIGRATION_WALLET, MIGRATION_PUBLICATION, "ghost.test")


@pytest.fixture
def other_ready_migration(db):
    return make_ready_migration(
        OTHER_MIGRATION_WALLET,
        OTHER_MIGRATION_PUBLICATION,
        "other.test",
    )


def fake_apply(*, raw_item, mapping_document, targets):
    """feed-ingest /apply for plain edges: each ``rss-{field}`` edge copies it."""
    bag: dict[str, Any] = {}
    for edge in mapping_document.get("mappings") or []:
        source = edge.get("sourceId") or ""
        if edge.get("resolve") or not source.startswith("rss-"):
            continue
        value = raw_item.get(source[4:])
        if value not in (None, ""):
            bag[edge["propertyName"]] = value
    return bag


@pytest.fixture
def feed_parser():
    """Stands in for feed-ingest /parse, which discovery reads feeds through."""
    from permapress_api.auto_publish.tests.fake_site import parse_feed  # noqa: PLC0415

    with mock.patch(
        "permapress_api.auto_publish.ingest_client.parse_feed_xml",
        side_effect=parse_feed,
    ) as parse:
        yield parse


@pytest.fixture
def sidecar():
    """The mapping sidecar, in process."""
    with mock.patch(
        "permapress_api.auto_publish.services.apply_mapping",
        side_effect=fake_apply,
    ) as apply:
        yield apply


def make_grant(wallet: str, **fields):
    from permapress_api.auto_publish.models import PublishAutomationGrant  # noqa: PLC0415

    defaults = {
        "wallet_address": wallet.lower(),
        "managed_address": MANAGED,
        "session_key_address": SESSION_KEY,
        "authorization_uid": "0x" + "ab" * 32,
        "status": PublishAutomationGrant.Status.ACTIVE,
    }
    return PublishAutomationGrant.objects.create(**{**defaults, **fields})


@pytest.fixture
def grant(db):
    """The Re-publish wallet's active automation grant."""
    return make_grant(MIGRATION_WALLET)
