"""
JSON-RPC reads from the chain over ``CHAIN_RPC_URL``, for handles (permapress 0281)
and keys the owner must remove (0301). A failed read is ``ChainUnavailableError``,
never a pass.
"""

from __future__ import annotations

from typing import Any

import httpx
from django.conf import settings
from eth_abi import decode as abi_decode
from eth_utils import keccak


class ChainUnavailableError(Exception):
    """A read failed or this deployment can't make it. The caller answers 503."""


def selector(signature: str) -> bytes:
    return keccak(text=signature)[:4]


def _rpc(method: str, params: list[Any]) -> bytes:
    url = settings.CHAIN_RPC_URL
    if not url:
        msg = "No RPC for this chain"
        raise ChainUnavailableError(msg)
    payload = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    try:
        res = httpx.post(url, json=payload, timeout=settings.CHAIN_RPC_TIMEOUT_SECONDS)
        res.raise_for_status()
        body = res.json()
    except (httpx.HTTPError, ValueError) as e:
        raise ChainUnavailableError(str(e)) from e
    if not isinstance(body, dict) or "result" not in body:
        raise ChainUnavailableError(
            str(body.get("error") if isinstance(body, dict) else body),
        )
    result = body["result"]
    if not isinstance(result, str) or not result.startswith("0x"):
        msg = f"Unexpected {method} result: {result!r}"
        raise ChainUnavailableError(msg)
    return bytes.fromhex(result[2:])


def eth_call(to: str, data: bytes) -> bytes:
    if not to:
        msg = "No contract address for this chain"
        raise ChainUnavailableError(msg)
    return _rpc("eth_call", [{"to": to, "data": "0x" + data.hex()}, "latest"])


def eth_get_code(address: str) -> bytes:
    """The account's bytecode; empty when nothing is deployed there."""
    return _rpc("eth_getCode", [address, "latest"])


def decode(types: list[str], data: bytes) -> tuple:
    try:
        return abi_decode(types, data)
    except Exception as e:  # eth_abi raises several decoding errors
        msg = f"Undecodable eth_call result: {e}"
        raise ChainUnavailableError(msg) from e
