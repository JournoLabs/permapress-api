from __future__ import annotations

from dataclasses import dataclass
from dataclasses import field

import httpx
import pytest
from eth_abi import encode
from eth_utils import keccak
from rest_framework.test import APIClient

from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.handles import chain

WALLET = "0x00000000000000000000000000000000000000a1"
MANAGED = "0x00000000000000000000000000000000000000b2"
STRANGER = "0x00000000000000000000000000000000000000c3"
EAS = "0x4200000000000000000000000000000000000021"
REGISTRY = "0x4200000000000000000000000000000000000020"
FACTORY = "0x76f47d88bfaf670f5208911181fcdc0e160cb16d"


def uid(n: int) -> str:
    return "0x" + f"{n:064x}"


def _selector(signature: str) -> str:
    return keccak(text=signature)[:4].hex()


@dataclass
class FakeChain:
    """An RPC that knows a few attestations, schemas and one managed account."""

    attestations: dict[str, dict] = field(default_factory=dict)
    schemas: dict[str, str] = field(default_factory=dict)
    managed: dict[str, str] = field(default_factory=lambda: {WALLET: MANAGED})
    down: bool = False
    calls: list[str] = field(default_factory=list)

    def attest(
        self,
        seed_uid: str,
        *,
        schema: str = "publication",
        attester: str = MANAGED,
        revoked_at: int = 0,
        schema_uid: str | None = None,
    ) -> None:
        self.attestations[seed_uid] = {
            "schema": schema_uid or chain.SCHEMA_UIDS[schema],
            "attester": attester,
            "revoked_at": revoked_at,
        }

    def post(self, url: str, *, json: dict, timeout: float) -> httpx.Response:
        request = httpx.Request("POST", url)
        if self.down:
            msg = "connection refused"
            raise httpx.ConnectError(msg, request=request)
        call = json["params"][0]
        to, data = call["to"].lower(), call["data"][2:]
        selector, args = data[:8], bytes.fromhex(data[8:])
        self.calls.append(selector)
        if to == EAS and selector == _selector("getAttestation(bytes32)"):
            result = self._attestation("0x" + args.hex())
        elif to == REGISTRY and selector == _selector("getSchema(bytes32)"):
            result = self._schema("0x" + args.hex())
        elif to == FACTORY and selector == _selector("getAddress(address,bytes)"):
            admin = "0x" + args[12:32].hex()
            account = self.managed.get(admin, "0x" + "0" * 39 + "f")
            result = encode(["address"], [account])
        else:
            return httpx.Response(
                200,
                json={"jsonrpc": "2.0", "id": 1, "error": {"code": -32000}},
                request=request,
            )
        return httpx.Response(
            200,
            json={"jsonrpc": "2.0", "id": 1, "result": "0x" + result.hex()},
            request=request,
        )

    def _attestation(self, seed_uid: str) -> bytes:
        a = self.attestations.get(seed_uid)
        zero = b"\x00" * 32
        if a is None:
            row = (
                zero,
                zero,
                0,
                0,
                0,
                zero,
                "0x" + "0" * 40,
                "0x" + "0" * 40,
                False,
                b"",
            )
        else:
            row = (
                bytes.fromhex(seed_uid[2:]),
                bytes.fromhex(a["schema"][2:]),
                1_700_000_000,
                0,
                a["revoked_at"],
                zero,
                "0x" + "0" * 40,
                a["attester"],
                True,
                b"",
            )
        return encode([chain._ATTESTATION], [row])  # noqa: SLF001

    def _schema(self, schema_uid: str) -> bytes:
        definition = self.schemas.get(schema_uid)
        zero = b"\x00" * 32
        if definition is None:
            row = (zero, "0x" + "0" * 40, False, "")
        else:
            row = (bytes.fromhex(schema_uid[2:]), "0x" + "0" * 40, True, definition)
        return encode([chain._SCHEMA_RECORD], [row])  # noqa: SLF001


@pytest.fixture
def fake_chain(monkeypatch, settings) -> FakeChain:
    settings.CHAIN_RPC_URL = "https://rpc.example.test"
    settings.CHAIN_EAS_ADDRESS = EAS
    settings.CHAIN_SCHEMA_REGISTRY_ADDRESS = REGISTRY
    settings.THIRDWEB_ACCOUNT_FACTORY_ADDRESS = FACTORY
    fake = FakeChain()
    monkeypatch.setattr(chain.httpx, "post", fake.post)
    return fake


@pytest.fixture
def handles_on(settings) -> None:
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def client(handles_on) -> APIClient:
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    return c


@pytest.fixture
def premium(db) -> Subscription:
    return Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_x",
        status="active",
    )


@pytest.fixture
def handles_testers(settings, monkeypatch) -> None:
    """Production, with handles on there for testers only (permapress 0305)."""
    from permapress_api import features  # noqa: PLC0415

    flags = {**features._flags()}  # noqa: SLF001
    flags["handles"] = {
        "on": ["development", "staging"],
        "testers": ["production"],
        "decision": "0281",
    }
    monkeypatch.setattr(features, "_flags", lambda: flags)
    settings.PERMAPRESS_ENV = "production"


@pytest.fixture
def handles_off(settings, monkeypatch) -> None:
    """Production, with handles off there for everyone, testers included."""
    from permapress_api import features  # noqa: PLC0415

    flags = {**features._flags()}  # noqa: SLF001
    flags["handles"] = {"on": ["development", "staging"], "decision": "0281"}
    monkeypatch.setattr(features, "_flags", lambda: flags)
    settings.PERMAPRESS_ENV = "production"
