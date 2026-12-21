"""
Client for the key signer (services/key-signer): session keys held in AWS KMS.

With KEY_SIGNER_URL set, each new grant's session key is a KMS key the signer creates;
Django keeps only its id and address, and feed-publish signs through the signer. Unset,
grants get local keys encrypted with AUTOMATION_KEY_SECRET, as before.

Django calls the signer as its create user (KEY_SIGNER_CREATE_ACCESS_KEY_ID /
KEY_SIGNER_CREATE_SECRET_ACCESS_KEY), which may create, tag and disable keys but not
sign. Each key is tagged with the grant's managed address (permapress 0319).
Requests are SigV4-signed for the Lambda function URL (service `lambda`), with the
standard library: botocore isn't a dependency, and the signature is checked against
AWS's JS signer in the tests.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from datetime import UTC
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

import httpx
from django.conf import settings

TIMEOUT_SECONDS = 10.0
HTTP_CREATED = 201
HTTP_NO_CONTENT = 204
HTTP_NOT_FOUND = 404
HTTP_CONFLICT = 409


class KeySignerError(Exception):
    """The signer refused, failed or couldn't be reached; nothing was changed here."""


class TagRouteMissingError(KeySignerError):
    """The signer has no /keys/tag yet: its stack predates managedAddress tags."""


class AlreadyTaggedError(KeySignerError):
    """The key already names another managed account; the signer never changes it."""


def enabled() -> bool:
    return bool(settings.KEY_SIGNER_URL)


def _hmac(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode(), hashlib.sha256).digest()


def sigv4_headers(  # noqa: PLR0913
    *,
    url: str,
    body: bytes,
    region: str,
    access_key_id: str,
    secret_access_key: str,
    now: datetime | None = None,
) -> dict[str, str]:
    """Headers for a SigV4-signed JSON POST to a Lambda function URL."""
    parts = urlsplit(url)
    host = parts.netloc
    path = parts.path or "/"
    when = (now or datetime.now(UTC)).astimezone(UTC)
    amz_date = when.strftime("%Y%m%dT%H%M%SZ")
    day = when.strftime("%Y%m%d")
    payload_hash = hashlib.sha256(body).hexdigest()
    headers = {
        "content-type": "application/json",
        "host": host,
        "x-amz-content-sha256": payload_hash,
        "x-amz-date": amz_date,
    }
    signed = ";".join(sorted(headers))
    canonical = "\n".join(
        [
            "POST",
            path,
            parts.query,
            "".join(f"{k}:{headers[k]}\n" for k in sorted(headers)),
            signed,
            payload_hash,
        ],
    )
    scope = f"{day}/{region}/lambda/aws4_request"
    to_sign = "\n".join(
        [
            "AWS4-HMAC-SHA256",
            amz_date,
            scope,
            hashlib.sha256(canonical.encode()).hexdigest(),
        ],
    )
    key = _hmac(f"AWS4{secret_access_key}".encode(), day)
    for part in (region, "lambda", "aws4_request"):
        key = _hmac(key, part)
    signature = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    headers["authorization"] = (
        f"AWS4-HMAC-SHA256 Credential={access_key_id}/{scope}, "
        f"SignedHeaders={signed}, Signature={signature}"
    )
    return headers


def _post(path: str, payload: dict[str, Any]) -> httpx.Response:
    url = f"{str(settings.KEY_SIGNER_URL).rstrip('/')}{path}"
    body = json.dumps(payload, separators=(",", ":")).encode()
    headers = sigv4_headers(
        url=url,
        body=body,
        region=settings.KEY_SIGNER_REGION,
        access_key_id=settings.KEY_SIGNER_CREATE_ACCESS_KEY_ID,
        secret_access_key=settings.KEY_SIGNER_CREATE_SECRET_ACCESS_KEY,
    )
    try:
        with httpx.Client(timeout=TIMEOUT_SECONDS) as client:
            return client.post(url, content=body, headers=headers)
    except httpx.HTTPError as exc:
        msg = f"The key signer couldn't be reached: {exc}"
        raise KeySignerError(msg) from exc


def create_key(grant_ref: str, managed_address: str) -> tuple[str, str]:
    """
    A new KMS session key for a grant, tagged with its managed account:
    (keyId, lowercased address).
    """
    res = _post("/keys", {"grantRef": grant_ref, "managedAddress": managed_address})
    if res.status_code != HTTP_CREATED:
        msg = f"The key signer didn't create a key: HTTP {res.status_code}"
        raise KeySignerError(msg)
    try:
        body = res.json()
        key_id, address = body["keyId"], body["address"]
    except (ValueError, KeyError, TypeError) as exc:
        msg = "The key signer's answer had no keyId and address"
        raise KeySignerError(msg) from exc
    if not isinstance(key_id, str) or not key_id or not isinstance(address, str):
        msg = "The key signer's answer had no keyId and address"
        raise KeySignerError(msg)
    return key_id, address.lower()


def tag_key(key_id: str, managed_address: str) -> None:
    """
    Tag a key made before /keys took managedAddress. The same address again is done.
    Raises TagRouteMissingError where the signer has no /keys/tag and
    AlreadyTaggedError where the key names another account.
    """
    res = _post("/keys/tag", {"keyId": key_id, "managedAddress": managed_address})
    if res.status_code == HTTP_NO_CONTENT:
        return
    error = ""
    try:
        body = res.json()
        if isinstance(body, dict):
            error = str(body.get("error") or "")
    except ValueError:
        pass
    if res.status_code == HTTP_NOT_FOUND and error == "not_found":
        msg = "The key signer has no /keys/tag route"
        raise TagRouteMissingError(msg)
    if res.status_code == HTTP_CONFLICT and error == "already_tagged":
        msg = f"Key {key_id} already names another managed account"
        raise AlreadyTaggedError(msg)
    msg = f"The key signer didn't tag key {key_id}: HTTP {res.status_code} {error}"
    msg = msg.rstrip()
    raise KeySignerError(msg)


def disable_key(key_id: str) -> None:
    """Disable a KMS session key and schedule its deletion. Repeating it is fine."""
    res = _post("/keys/disable", {"keyId": key_id})
    if res.status_code != HTTP_NO_CONTENT:
        msg = f"The key signer didn't disable key {key_id}: HTTP {res.status_code}"
        raise KeySignerError(msg)
