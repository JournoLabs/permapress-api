"""HTTP client for the internal feed-publish Node sidecar."""

from __future__ import annotations

import logging
from typing import Any

import httpx
from django.conf import settings

logger = logging.getLogger(__name__)

HTTP_ERROR_STATUS = 400


def _base_url() -> str:
    return str(settings.FEED_PUBLISH_URL).rstrip("/")


# Outcomes feed-publish reports for what landed under a run's nonce key
# (services/feed-publish/src/nonceKey.js). `none` comes only from /lookup. `partial`
# (Seed 0.8.3): a publish sent in parts landed some, but not the part with the Post;
# since Seed 0.8.4 a publish under the same key sends the rest.
LANDED_OUTCOMES = frozenset({"none", "sealed", "partial", "reverted", "needs_check"})
# Reading a block or EntryPoint's logs is one RPC round, not a publish.
CHAIN_READ_TIMEOUT_SECONDS = 30.0


def _error_message(res: httpx.Response, body: Any) -> str:
    err = body.get("error") if isinstance(body, dict) else None
    if isinstance(err, str) and err:
        return err
    return f"feed-publish HTTP {res.status_code}"


def _post(
    path: str,
    payload: dict[str, Any],
    timeout: float,
) -> tuple[httpx.Response, Any]:
    # feed-publish refuses a chain other than its own (409), so a Django and a
    # sidecar configured for different chains fail loudly instead of sealing.
    body_out = {"chainId": int(settings.CHAIN_ID), **payload}
    with httpx.Client(timeout=timeout) as client:
        res = client.post(f"{_base_url()}{path}", json=body_out)
    body: Any
    try:
        body = res.json()
    except ValueError:
        body = {"error": res.text or f"HTTP {res.status_code}"}
    return res, body


class UpdateRefusedError(RuntimeError):
    """
    feed-publish read the post and sent nothing (0269): `HEAD_CHANGED` (it changed
    since the head Django expected), `HEAD_UNKNOWN`, `UNPUBLISHED` or `SEED_NOT_FOUND`.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


UPDATE_REFUSALS = frozenset(
    {"HEAD_CHANGED", "HEAD_UNKNOWN", "UNPUBLISHED", "SEED_NOT_FOUND"},
)


def _head(body: dict[str, Any]) -> dict[str, str] | None:
    """The post's property attestation uids after a publish, read by feed-publish."""
    head = body.get("head")
    if not isinstance(head, dict):
        return None
    return {k: v for k, v in head.items() if isinstance(k, str) and isinstance(v, str)}


def _landed(body: dict[str, Any]) -> dict[str, Any]:
    """The fields Django keeps from an outcome feed-publish reported."""
    out: dict[str, Any] = {"outcome": body["outcome"]}
    head = _head(body)
    if head is not None:
        out["head"] = head
    seed_uid = body.get("seedUid")
    if isinstance(seed_uid, str) and seed_uid.strip():
        out["seedUid"] = seed_uid.strip()
    for key in ("transactionHash", "error"):
        if isinstance(body.get(key), str):
            out[key] = body[key]
    for key in ("seedUids", "transactionHashes"):
        if isinstance(body.get(key), list):
            out[key] = [u for u in body[key] if isinstance(u, str)]
    sent = body.get("bytesSent")
    if isinstance(sent, int) and not isinstance(sent, bool):
        out["bytesSent"] = sent
    if out["outcome"] == "sealed" and "seedUid" not in out:
        msg = "feed-publish reported a seal with no seedUid"
        raise RuntimeError(msg)
    return out


def read_block() -> int:
    """The chain's current block, saved before a run's first publish under a key."""
    res, body = _post("/block", {}, CHAIN_READ_TIMEOUT_SECONDS)
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    block = body.get("blockNumber") if isinstance(body, dict) else None
    if not isinstance(block, int) or isinstance(block, bool) or block < 0:
        msg = "feed-publish /block returned no blockNumber"
        raise RuntimeError(msg)
    return block


def lookup_nonce_key(  # noqa: PLR0913
    *,
    managed_address: str,
    nonce_key: str,
    from_block: int,
    kind: str = "create",
    seed_uid: str = "",
    model_name: str = "",
) -> dict[str, Any]:
    """
    What landed under a run's nonce key, read from EntryPoint by feed-publish. A
    stand-in's key is looked up with its `model_name`, Identity (permapress 0251).

    Returns { outcome: none | sealed | partial | reverted | needs_check, seedUid?,
    seedUids?, transactionHash?, transactionHashes?, error? }. Raises when the chain
    can't be read. `kind="update"` with the post's `seed_uid` reads an update's key:
    `sealed` then means its changed properties are on that post.
    """
    payload: dict[str, Any] = {
        "managedAddress": managed_address,
        "nonceKey": nonce_key,
        "fromBlock": from_block,
    }
    if kind == "update":
        payload["kind"] = "update"
        payload["seedUid"] = seed_uid
    if model_name:
        payload["modelName"] = model_name
    res, body = _post("/lookup", payload, CHAIN_READ_TIMEOUT_SECONDS)
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    if not isinstance(body, dict) or body.get("outcome") not in LANDED_OUTCOMES:
        msg = "feed-publish /lookup returned no outcome"
        raise RuntimeError(msg)
    return _landed(body)


def read_gas(*, managed_address: str, nonce_key: str, from_block: int) -> int | None:
    """
    The gas what landed under a run's nonce key used, for the Re-publish report.
    None when the lookup isn't sealed yet; raises when the chain can't be read.
    """
    res, body = _post(
        "/gas",
        {
            "managedAddress": managed_address,
            "nonceKey": nonce_key,
            "fromBlock": from_block,
        },
        CHAIN_READ_TIMEOUT_SECONDS,
    )
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    if not isinstance(body, dict) or body.get("outcome") != "sealed":
        return None
    gas = body.get("gasUsed")
    return int(gas) if isinstance(gas, str) and gas.isdigit() else None


ANCHOR_OUTCOMES = frozenset({"anchored", "retry", "stopped"})


def anchor_publish(  # noqa: PLR0913
    *,
    seed_uid: str,
    managed_address: str,
    session_key: dict[str, Any],
    nonce_key: str,
    from_block: int,
    executor_address: str = "",
    resume_from: dict[str, Any] | None = None,
    anchor_try: int | None = None,
) -> dict[str, Any]:
    """
    Make the preserved copy of the Publish a run sealed under `nonce_key` (permapress
    0264, feed-publish /anchor). `anchor_try` names this try in the key signer's log
    (`anchor:<run id>:<try>`, permapress 0319).

    Returns feed-publish's answer: { outcome: "anchored", anchorUid, manifestTx,
    coveredUntil, alreadyAnchored }, { outcome: "retry", code, resume? } or
    { outcome: "stopped", reason }. Raises on any other answer, a timeout included.
    """
    payload: dict[str, Any] = {
        "seedUid": seed_uid,
        "managedAddress": managed_address,
        **session_key,
        "nonceKey": nonce_key,
        "fromBlock": from_block,
    }
    if executor_address:
        payload["executorAddress"] = executor_address
    if resume_from:
        payload["resumeFrom"] = resume_from
    if anchor_try is not None:
        payload["anchorTry"] = anchor_try
    timeout = float(settings.FEED_PUBLISH_TIMEOUT_SECONDS)
    res, body = _post("/anchor", payload, timeout)
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    if not isinstance(body, dict) or body.get("outcome") not in ANCHOR_OUTCOMES:
        msg = "feed-publish /anchor returned no outcome"
        raise RuntimeError(msg)
    if body["outcome"] == "anchored" and not isinstance(body.get("anchorUid"), str):
        msg = "feed-publish reported an anchor with no anchorUid"
        raise RuntimeError(msg)
    return body


def publish_property_bag(  # noqa: PLR0913
    *,
    managed_address: str,
    session_key: dict[str, Any],
    property_bag: dict[str, Any],
    nonce_key: str,
    from_block: int,
    executor_address: str = "",
    model_name: str = "",
) -> dict[str, Any]:
    """
    Seal a Post from a mapped property bag via the feed-publish sidecar, under the
    run's nonce key, or with `model_name` Identity a stand-in under its own (0251).
    `session_key` is grants.session_key_for_publish's dict.

    Returns { outcome: "sealed", seedUid }. When the key is already spent, feed-publish
    sends nothing and reports what landed under it instead: `sealed` with that seedUid,
    `reverted`, or `needs_check` (`partial` only from a sidecar older than Seed 0.8.4).
    Raises on every other failure, including a timeout and Seed not knowing whether its
    send landed; the run's key settles those on Try again.
    """
    payload: dict[str, Any] = {
        "managedAddress": managed_address,
        **session_key,
        "propertyBag": property_bag,
        "nonceKey": nonce_key,
        "fromBlock": from_block,
    }
    if executor_address:
        # The executor the session key was enrolled for. feed-publish refuses
        # another (409), so a stale grant fails with a renew message instead of
        # an on-chain revert.
        payload["executorAddress"] = executor_address
    if model_name:
        payload["modelName"] = model_name
    timeout = float(settings.FEED_PUBLISH_TIMEOUT_SECONDS)
    res, body = _post("/publish", payload, timeout)
    if isinstance(body, dict) and body.get("outcome") in LANDED_OUTCOMES - {"none"}:
        return _landed(body)
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    seed_uid = body.get("seedUid") if isinstance(body, dict) else None
    head = _head(body) if isinstance(body, dict) else None
    if not isinstance(seed_uid, str) or not seed_uid.strip():
        msg = "feed-publish /publish returned no seedUid"
        raise RuntimeError(msg)
    out: dict[str, Any] = {"outcome": "sealed", "seedUid": seed_uid.strip()}
    if head is not None:
        out["head"] = head
    return out


def publish_update_bag(  # noqa: PLR0913
    *,
    managed_address: str,
    session_key: dict[str, Any],
    seed_uid: str,
    patch: dict[str, Any],
    expect_head: dict[str, str] | None,
    nonce_key: str,
    from_block: int,
    executor_address: str = "",
) -> dict[str, Any]:
    """
    Publish changed properties onto an existing Post as a `patch` (0269), under the
    update's nonce key. feed-publish loads the post from EAS, and sends nothing when
    its head differs from `expect_head` (None: don't check) or it was unpublished:
    those raise UpdateRefusedError. Otherwise as publish_property_bag.
    """
    payload: dict[str, Any] = {
        "managedAddress": managed_address,
        **session_key,
        "seedUid": seed_uid,
        "propertyBag": patch,
        "nonceKey": nonce_key,
        "fromBlock": from_block,
    }
    if expect_head is None:
        payload["overrideHead"] = True
    else:
        payload["expectHead"] = expect_head
    if executor_address:
        payload["executorAddress"] = executor_address
    timeout = float(settings.FEED_PUBLISH_TIMEOUT_SECONDS)
    res, body = _post("/update", payload, timeout)
    if isinstance(body, dict) and body.get("code") in UPDATE_REFUSALS:
        raise UpdateRefusedError(body["code"], _error_message(res, body))
    if isinstance(body, dict) and body.get("outcome") in LANDED_OUTCOMES - {"none"}:
        return _landed(body)
    if res.status_code >= HTTP_ERROR_STATUS:
        raise RuntimeError(_error_message(res, body))
    msg = "feed-publish /update returned no outcome"
    raise RuntimeError(msg)
