# ruff: noqa: RUF001 -- the reasons are shown to the reader with the app's typography
"""
Whether a seed can be a handle's target, read from the chain itself (permapress 0281).

Two ``eth_call`` reads over ``CHAIN_RPC_URL``: ``EAS.getAttestation(seedUid)`` for the
attester, schema and revocation, and ``factory.getAddress(wallet, 0x)`` for the
thirdweb managed account that attests the wallet's records. Not the EAS indexer, which
lags a fresh Publish and doesn't exist on the twin. A schema outside the three
constants costs a third read, of the SchemaRegistry. Any read failing is
``ChainUnavailableError``, never a pass.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

import httpx  # noqa: F401 -- tests patch chain.httpx.post
from django.conf import settings
from eth_abi import encode
from eth_utils import keccak

from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.chain_rpc import decode as _decode
from permapress_api.chain_rpc import eth_call as _eth_call
from permapress_api.chain_rpc import selector as _selector

__all__ = ["ChainUnavailableError"]

_ATTESTATION = (
    "(bytes32,bytes32,uint64,uint64,uint64,bytes32,address,address,bool,bytes)"
)
_SCHEMA_RECORD = "(bytes32,address,bool,string)"
_ZERO_UID = b"\x00" * 32
_UID = re.compile(r"0x[0-9a-fA-F]{64}")


def seed_schema_uid(definition: str) -> str:
    """
    Seed's schema uid for ``definition``: keccak256(abi.encodePacked(definition,
    address(0), true)), the same on every chain (Seed's ``seedSchemaUid.ts``).
    """
    packed = definition.encode() + b"\x00" * 20 + b"\x01"
    return "0x" + keccak(packed).hex()


# The schemas a handle may point at, by the name the app shows. Seed names a model's
# schema ``bytes32 <easName(model)>``.
SCHEMA_UIDS: dict[str, str] = {
    name: seed_schema_uid(f"bytes32 {name}")
    for name in ("identity", "publication", "portfolio")
}
_SCHEMA_BY_UID = {uid: name for name, uid in SCHEMA_UIDS.items()}


class TargetRefusedError(Exception):
    """The seed can't be this wallet's handle target. The caller answers 422."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


NOT_FOUND = "There’s no record with that id."
REVOKED = "That record was unpublished."
NOT_A_PAGE = "Only an identity, a publication or a portfolio can have a handle."
NOT_YOURS = "That page wasn’t published from this account."


@dataclass(frozen=True)
class Target:
    seed_uid: str
    schema: str  # identity | publication | portfolio


def managed_account(wallet: str) -> str:
    """The thirdweb managed account ``wallet`` administers, with no salt (Phase 0)."""
    data = _selector("getAddress(address,bytes)") + encode(
        ["address", "bytes"],
        [wallet, b""],
    )
    (address,) = _decode(
        ["address"],
        _eth_call(settings.THIRDWEB_ACCOUNT_FACTORY_ADDRESS, data),
    )
    return address.lower()


def _schema_by_registry(schema_uid: str) -> str | None:
    """
    A seed schema registered under an older SDK's name (``bytes32 publications``),
    which the site's Query still renders: Seed's fuzzy name match, registered as Seed
    registers it (zero resolver, revocable), so its uid is ``seed_schema_uid`` of the
    definition.
    """
    data = _selector("getSchema(bytes32)") + bytes.fromhex(schema_uid[2:])
    ((uid, _resolver, _revocable, definition),) = _decode(
        [_SCHEMA_RECORD],
        _eth_call(settings.CHAIN_SCHEMA_REGISTRY_ADDRESS, data),
    )
    if uid == _ZERO_UID or not definition.startswith("bytes32 "):
        return None
    if seed_schema_uid(definition) != schema_uid:
        return None
    key = re.sub(r"[^a-z0-9]", "", definition[len("bytes32 ") :].lower())
    if len(key) > 3 and key.endswith("s") and not key.endswith("ss"):  # noqa: PLR2004
        key = key[:-1]
    return key if key in SCHEMA_UIDS else None


def check_target(wallet: str, seed_uid: str) -> Target:
    """
    The seed ``wallet`` may point a handle at: attested, not revoked, an identity,
    publication or portfolio, and attested by the wallet itself or its managed account
    (Phase 0, checks 1-3). The legacy executor-module attester never counts.
    """
    if not _UID.fullmatch(seed_uid):
        raise TargetRefusedError(NOT_FOUND)
    seed_uid = seed_uid.lower()
    data = _selector("getAttestation(bytes32)") + bytes.fromhex(seed_uid[2:])
    (
        (uid, schema, _time, _expires, revoked_at, _ref, _recipient, attester, *_rest),
    ) = _decode(
        [_ATTESTATION],
        _eth_call(settings.CHAIN_EAS_ADDRESS, data),
    )
    if uid == _ZERO_UID:
        raise TargetRefusedError(NOT_FOUND)
    if revoked_at:
        raise TargetRefusedError(REVOKED)
    schema_uid = "0x" + schema.hex()
    name = _SCHEMA_BY_UID.get(schema_uid) or _schema_by_registry(schema_uid)
    if name is None:
        raise TargetRefusedError(NOT_A_PAGE)
    attester = attester.lower()
    wallet = wallet.lower()
    if attester != wallet and attester != managed_account(wallet):
        raise TargetRefusedError(NOT_YOURS)
    return Target(seed_uid=seed_uid, schema=name)
