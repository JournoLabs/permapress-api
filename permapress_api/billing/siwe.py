"""Thirdweb-compatible SIWE login payload generate/verify (EOA personal_sign)."""

from __future__ import annotations

import secrets
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from typing import Any

from django.conf import settings
from eth_account import Account
from eth_account.messages import encode_defunct
from eth_utils import is_address
from eth_utils import to_checksum_address

DEFAULT_LOGIN_PAYLOAD_EXPIRATION_SECONDS = 60 * 10
DEFAULT_LOGIN_STATEMENT = (
    "Please ensure that the domain above matches the URL of the current website."
)
DEFAULT_LOGIN_VERSION = "1"


def normalize_wallet(address: str) -> str:
    if not is_address(address):
        msg = "Invalid address"
        raise ValueError(msg)
    return to_checksum_address(address).lower()


def normalize_wallet_safe(address: str) -> str | None:
    try:
        return normalize_wallet(address)
    except ValueError, TypeError:
        return None


def generate_login_payload(address: str, chain_id: int | None = None) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    expiration = timedelta(seconds=DEFAULT_LOGIN_PAYLOAD_EXPIRATION_SECONDS)
    domain = settings.AUTH_DOMAIN
    payload: dict[str, Any] = {
        "address": address,
        "domain": domain,
        "expiration_time": (now + expiration).isoformat().replace("+00:00", "Z"),
        "invalid_before": (now - expiration).isoformat().replace("+00:00", "Z"),
        "issued_at": now.isoformat().replace("+00:00", "Z"),
        "nonce": secrets.token_hex(32),
        "statement": DEFAULT_LOGIN_STATEMENT,
        "uri": domain,
        "version": DEFAULT_LOGIN_VERSION,
    }
    if chain_id is not None:
        payload["chain_id"] = str(chain_id)
    return payload


def create_login_message(payload: dict[str, Any]) -> str:
    """EIP-4361 message matching thirdweb's createLoginMessage."""
    header = f"{payload['domain']} wants you to sign in with your Ethereum account:"
    prefix = f"{header}\n{payload['address']}"
    statement = payload.get("statement") or ""
    prefix = f"{prefix}\n\n{statement}"
    if statement:
        prefix += "\n"

    suffix_parts: list[str] = []
    if payload.get("uri"):
        suffix_parts.append(f"URI: {payload['uri']}")
    suffix_parts.append(f"Version: {payload['version']}")
    if payload.get("chain_id"):
        suffix_parts.append(f"Chain ID: {payload['chain_id']}")
    suffix_parts.append(f"Nonce: {payload['nonce']}")
    suffix_parts.append(f"Issued At: {payload['issued_at']}")
    suffix_parts.append(f"Expiration Time: {payload['expiration_time']}")
    if payload.get("invalid_before"):
        suffix_parts.append(f"Not Before: {payload['invalid_before']}")
    resources = payload.get("resources")
    if resources:
        suffix_parts.append(
            "\n".join(["Resources:", *[f"- {r}" for r in resources]]),
        )
    suffix = "\n".join(suffix_parts)
    return f"{prefix}\n{suffix}"


def _parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def recover_personal_signer(message: str, signature: str) -> str | None:
    """The address that personal_signed ``message``, lowercased; None if unreadable."""
    try:
        recovered = Account.recover_message(
            encode_defunct(text=message),
            signature=signature,
        )
    except Exception:  # noqa: BLE001 -- eth_keys raises its own types for a bad signature
        return None
    return str(recovered).lower()


def verify_login_payload(  # noqa: PLR0911
    payload: dict[str, Any],
    signature: str,
) -> tuple[bool, str | None]:
    """Return (valid, error_message)."""
    domain = settings.AUTH_DOMAIN
    if payload.get("domain") != domain:
        msg = (
            f"Expected domain '{domain}' does not match "
            f"domain on payload '{payload.get('domain')}'"
        )
        return False, msg

    if payload.get("statement") != DEFAULT_LOGIN_STATEMENT:
        msg = (
            f"Expected statement '{DEFAULT_LOGIN_STATEMENT}' does not match "
            f"statement on payload '{payload.get('statement')}'"
        )
        return False, msg

    if payload.get("version") != DEFAULT_LOGIN_VERSION:
        msg = (
            f"Expected version '{DEFAULT_LOGIN_VERSION}' does not match "
            f"version on payload '{payload.get('version')}'"
        )
        return False, msg

    try:
        now = datetime.now(tz=UTC)
        if now < _parse_iso(payload["invalid_before"]):
            return False, "Payload is not yet valid"
        if now > _parse_iso(payload["expiration_time"]):
            return False, "Payload has expired"
    except KeyError, ValueError, TypeError:
        return False, "Invalid payload timestamps"

    try:
        message = create_login_message(payload)
    except KeyError, ValueError, TypeError:
        return False, "Invalid payload"

    signer = recover_personal_signer(message, signature)
    if signer is None or signer != str(payload.get("address", "")).lower():
        return False, "Invalid signature"
    return True, None
