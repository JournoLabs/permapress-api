from __future__ import annotations

from typing import Any
from unittest import mock

import httpx
import pytest
from eth_abi import encode
from eth_utils import keccak

from permapress_api import chain_rpc

CHAIN_BLOCK = 1_000


@pytest.fixture(autouse=True)
def chain_block():
    """Stands in for feed-publish /block, read before a run's first publish."""
    with mock.patch(
        "permapress_api.auto_publish.services.read_block",
        return_value=CHAIN_BLOCK,
    ) as read:
        yield read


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
