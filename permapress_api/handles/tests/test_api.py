from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.models import Handle
from permapress_api.handles.tests.conftest import STRANGER
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import FakeChain
from permapress_api.handles.tests.conftest import uid

pytestmark = pytest.mark.django_db


def _claim(client: APIClient, handle: str = "kaxline", seed_uid: str = uid(1)):
    return client.post(
        "/api/handles",
        {"handle": handle, "seedUid": seed_uid},
        format="json",
    )


def _row(handle: str = "kaxline", wallet: str = WALLET, **kw) -> Handle:
    return Handle.objects.create(
        handle=handle,
        wallet_address=wallet,
        seed_uid=kw.pop("seed_uid", uid(1)),
        schema=kw.pop("schema", "publication"),
        **kw,
    )


def test_schema_uids_are_seeds() -> None:
    """Pinned against Seed's seedSchemaUid, checked with ethers' solidityPacked."""
    pinned = (
        "0xe75f4659c7ae605827da7df02a1151220c544484050b4e6273052ee7ee66e4a6",
        "0xc539cdb610915e81620830cbee0eb976cab741cd2f4203db1144696bc137cb15",
        "0x13dad86609415bd56634f068349549cdba2f8cfbd7584df2be9a32ce39954855",
    )
    names = ("identity", "publication", "portfolio")
    assert tuple(chain.SCHEMA_UIDS[n] for n in names) == pinned


# --- the flag -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("get", "/api/handles/check?handle=kax"),
        ("get", "/api/handles"),
        ("post", "/api/handles"),
        ("patch", "/api/handles/kaxline"),
        ("delete", "/api/handles/kaxline"),
        ("get", "/api/handles/kaxline/resolve"),
    ],
)
def test_flag_off_is_404(handles_off, method: str, path: str) -> None:
    _row()
    c = APIClient()
    c.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    assert getattr(c, method)(path).status_code == status.HTTP_404_NOT_FOUND


def test_capability_follows_the_flag(handles_off, settings) -> None:
    assert "handles" not in APIClient().get("/health").json()["capabilities"]
    settings.PERMAPRESS_ENV = "staging"
    assert "handles" in APIClient().get("/health").json()["capabilities"]


# --- check ------------------------------------------------------------------------


def test_check_needs_a_jwt(handles_on) -> None:
    assert (
        APIClient().get("/api/handles/check?handle=kax").status_code
        == status.HTTP_401_UNAUTHORIZED
    )


def test_check_answers(client: APIClient) -> None:
    _row(wallet=STRANGER)
    assert client.get("/api/handles/check?handle=KaxLine").json() == {
        "handle": "kaxline",
        "answer": "taken",
        "reason": rules.TAKEN,
    }
    assert client.get("/api/handles/check?handle=fresh").json()["answer"] == "available"
    assert (
        client.get("/api/handles/check?handle=pricing").json()["answer"] == "reserved"
    )
    body = client.get("/api/handles/check?handle=a--b").json()
    assert body == {
        "handle": "a--b",
        "answer": "invalid",
        "reason": rules.DOUBLE_HYPHEN,
    }


# --- claim ------------------------------------------------------------------------


def test_claim(client: APIClient, premium, fake_chain: FakeChain) -> None:
    fake_chain.attest(uid(1), schema="portfolio")
    res = _claim(client, "KaxLine")
    assert res.status_code == status.HTTP_201_CREATED
    body = res.json()
    assert body["handle"] == "kaxline"
    assert body["seedUid"] == uid(1)
    assert body["schema"] == "portfolio"
    assert body["kind"] == "included"
    assert body["retiredAt"] is None
    assert body["opensUntil"] is None
    row = Handle.objects.get(pk="kaxline")
    assert row.wallet_address == WALLET


def test_claim_attested_by_the_wallet_itself(client, premium, fake_chain) -> None:
    fake_chain.attest(uid(1), attester=WALLET)
    assert _claim(client).status_code == status.HTTP_201_CREATED
    # The managed account wasn't needed.
    assert len(fake_chain.calls) == 1


def test_without_premium_a_claim_is_bought(client, fake_chain) -> None:
    res = _claim(client)
    assert res.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert res.json()["error"] == "purchase_required"


def test_after_premium_ended_a_claim_is_bought(client, premium, fake_chain) -> None:
    premium.status = "canceled"
    premium.save()
    res = _claim(client)
    assert res.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert res.json()["error"] == "purchase_required"


def test_claim_taken(client, premium, fake_chain) -> None:
    _row(wallet=STRANGER, retired_at=timezone.now())
    res = _claim(client)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"error": "taken", "reason": rules.TAKEN}


@pytest.mark.parametrize(
    ("handle", "error"),
    [("ab", "invalid"), ("admin", "reserved")],
)
def test_claim_refuses_what_check_refuses(
    client,
    premium,
    fake_chain,
    handle,
    error,
) -> None:
    res = _claim(client, handle)
    assert res.status_code == status.HTTP_400_BAD_REQUEST
    assert res.json()["error"] == error


def test_claim_when_the_included_handle_is_in_use(client, premium, fake_chain) -> None:
    fake_chain.attest(uid(1))
    _row("first")
    res = _claim(client)
    assert res.status_code == status.HTTP_402_PAYMENT_REQUIRED
    assert res.json()["error"] == "purchase_required"


def test_the_included_claim_is_used_once(client, premium, fake_chain) -> None:
    """Retiring the included handle doesn't give another (0303)."""
    fake_chain.attest(uid(1))
    _row("first", retired_at=timezone.now())
    assert _claim(client).status_code == status.HTTP_402_PAYMENT_REQUIRED


def test_a_bought_handle_leaves_the_included_claim(client, premium, fake_chain) -> None:
    fake_chain.attest(uid(1))
    _row("first", kind="bought")
    assert _claim(client).status_code == status.HTTP_201_CREATED


@pytest.mark.parametrize(
    ("setup", "reason"),
    [
        ({}, chain.NOT_FOUND),
        ({"revoked_at": 1_700_000_100}, chain.REVOKED),
        ({"schema_uid": uid(99)}, chain.NOT_A_PAGE),
        ({"attester": STRANGER}, chain.NOT_YOURS),
        # The legacy executor module attests for everyone, so it never counts.
        ({"attester": "0x" + "e" * 40}, chain.NOT_YOURS),
    ],
)
def test_claim_target_refused(client, premium, fake_chain, setup, reason) -> None:
    if setup:
        fake_chain.attest(uid(1), **setup)
    res = _claim(client)
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert res.json() == {"error": "target", "reason": reason}
    assert not Handle.objects.exists()


@pytest.mark.parametrize("seed_uid", ["kaxline-dc853e28", uid(1) + "\n"])
def test_claim_malformed_seed_uid(client, premium, fake_chain, seed_uid) -> None:
    fake_chain.attest(uid(1))
    res = _claim(client, seed_uid=seed_uid)
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert fake_chain.calls == []


def test_claim_older_sdk_schema_name(client, premium, fake_chain) -> None:
    """A seed under `bytes32 publications`, which the site's Query still renders."""
    older = chain.seed_schema_uid("bytes32 publications")
    fake_chain.schemas[older] = "bytes32 publications"
    fake_chain.attest(uid(1), schema_uid=older)
    res = _claim(client)
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["schema"] == "publication"


def test_claim_schema_not_registered_as_seed_registers_it(
    client,
    premium,
    fake_chain,
) -> None:
    # The definition reads right, but the uid isn't Seed's for it (another resolver).
    fake_chain.schemas[uid(98)] = "bytes32 publication"
    fake_chain.attest(uid(1), schema_uid=uid(98))
    assert _claim(client).json()["reason"] == chain.NOT_A_PAGE


def test_claim_chain_down_is_503(client, premium, fake_chain) -> None:
    fake_chain.down = True
    res = _claim(client)
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
    assert res.json()["error"] == "chain_unavailable"
    assert not Handle.objects.exists()


def test_claim_rpc_error_is_503(client, premium, fake_chain, settings) -> None:
    fake_chain.attest(uid(1))
    settings.THIRDWEB_ACCOUNT_FACTORY_ADDRESS = (
        "0x" + "d" * 40
    )  # the fake answers an error
    assert _claim(client).status_code == status.HTTP_503_SERVICE_UNAVAILABLE


def test_claim_without_a_factory_is_503(client, premium, fake_chain, settings) -> None:
    fake_chain.attest(uid(1))
    settings.THIRDWEB_ACCOUNT_FACTORY_ADDRESS = ""
    assert _claim(client).status_code == status.HTTP_503_SERVICE_UNAVAILABLE


# --- list -------------------------------------------------------------------------


def test_list(client, premium) -> None:
    retired_at = timezone.now() - timedelta(days=10)
    _row("old", retired_at=retired_at, kind="bought")
    _row("kaxline")
    _row("theirs", wallet=STRANGER)
    body = client.get("/api/handles").json()
    assert [h["handle"] for h in body["handles"]] == ["old", "kaxline"]
    assert body["included"] == 1
    assert body["used"] == 1
    old = body["handles"][0]
    assert old["opensUntil"] is not None
    assert old["kind"] == "bought"
    assert body["handles"][1]["changesLeft"] == rules.CHANGES_PER_YEAR
    assert body["handles"][1]["nextChangeOn"] is None


def test_list_keeps_working_after_premium_ends(client, premium) -> None:
    premium.status = "canceled"
    premium.save()
    _row()
    body = client.get("/api/handles").json()
    assert body["included"] == 0
    assert len(body["handles"]) == 1


# --- point elsewhere --------------------------------------------------------------


def test_point_elsewhere(client, premium, fake_chain) -> None:
    _row(pointed_at=timezone.now() - timedelta(days=1))
    fake_chain.attest(uid(2), schema="identity")
    res = client.patch("/api/handles/KAXLINE", {"seedUid": uid(2)}, format="json")
    assert res.status_code == status.HTTP_200_OK
    row = Handle.objects.get(pk="kaxline")
    assert (row.seed_uid, row.schema) == (uid(2), "identity")
    assert timezone.now() - row.pointed_at < timedelta(seconds=5)


def test_point_runs_the_target_check(client, premium, fake_chain) -> None:
    _row()
    fake_chain.attest(uid(2), attester=STRANGER)
    res = client.patch("/api/handles/kaxline", {"seedUid": uid(2)}, format="json")
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert Handle.objects.get(pk="kaxline").seed_uid == uid(1)


def test_point_someone_elses_handle_is_404(client, premium, fake_chain) -> None:
    _row(wallet=STRANGER)
    assert (
        client.patch(
            "/api/handles/kaxline",
            {"seedUid": uid(2)},
            format="json",
        ).status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_point_a_retired_handle(client, premium, fake_chain) -> None:
    _row(retired_at=timezone.now())
    assert (
        client.patch(
            "/api/handles/kaxline",
            {"seedUid": uid(2)},
            format="json",
        ).status_code
        == status.HTTP_409_CONFLICT
    )


def test_point_after_premium_ended(client, premium, fake_chain) -> None:
    """No handle needs a subscription to point it (0303)."""
    _row()
    fake_chain.attest(uid(2))
    premium.status = "unpaid"
    premium.save()
    res = client.patch("/api/handles/kaxline", {"seedUid": uid(2)}, format="json")
    assert res.status_code == status.HTTP_200_OK


# --- undo -------------------------------------------------------------------------


def test_undo_inside_the_first_minute(client) -> None:
    _row(claimed_at=timezone.now() - timedelta(seconds=30))
    assert (
        client.delete("/api/handles/kaxline").status_code == status.HTTP_204_NO_CONTENT
    )
    assert not Handle.objects.exists()


def test_undo_after_the_first_minute(client) -> None:
    _row(claimed_at=timezone.now() - timedelta(seconds=61))
    res = client.delete("/api/handles/kaxline")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "undo_expired"
    assert Handle.objects.exists()


def test_a_bought_claim_has_no_undo(client) -> None:
    _row(kind="bought", claimed_at=timezone.now() - timedelta(seconds=10))
    res = client.delete("/api/handles/kaxline")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "bought"
    assert Handle.objects.exists()


def test_a_retired_claim_has_no_undo(client) -> None:
    _row(claimed_at=timezone.now() - timedelta(seconds=10))
    assert client.post("/api/handles/kaxline/retire").status_code == status.HTTP_200_OK
    res = client.delete("/api/handles/kaxline")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "retired"
    assert Handle.objects.get().retired_at is not None
    assert client.get("/api/handles").json()["used"] == 1


def test_undo_someone_elses_handle_is_404(client) -> None:
    _row(wallet=STRANGER)
    assert (
        client.delete("/api/handles/kaxline").status_code == status.HTTP_404_NOT_FOUND
    )


# --- resolve ----------------------------------------------------------------------


def test_resolve_needs_no_auth(handles_on) -> None:
    _row(schema="portfolio")
    res = APIClient().get("/api/handles/KaxLine/resolve")
    assert res.status_code == status.HTTP_200_OK
    assert res.json() == {"seedUid": uid(1), "schema": "portfolio"}


def test_resolve_unknown_is_404(handles_on) -> None:
    assert (
        APIClient().get("/api/handles/nobody/resolve").status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_resolve_retired_for_a_year(handles_on) -> None:
    _row("recent", retired_at=timezone.now() - timedelta(days=364))
    _row("lapsed", retired_at=timezone.now() - timedelta(days=366))
    assert (
        APIClient().get("/api/handles/recent/resolve").status_code == status.HTTP_200_OK
    )
    assert (
        APIClient().get("/api/handles/lapsed/resolve").status_code
        == status.HTTP_404_NOT_FOUND
    )


def test_resolve_after_premium_ended(handles_on) -> None:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_x",
        status="canceled",
    )
    _row()
    assert (
        APIClient().get("/api/handles/kaxline/resolve").status_code
        == status.HTTP_200_OK
    )


def test_resolve_another_chains_handle_is_404(handles_on, settings) -> None:
    _row(chain_id=31337)
    assert (
        APIClient().get("/api/handles/kaxline/resolve").status_code
        == status.HTTP_404_NOT_FOUND
    )


@pytest.mark.parametrize("body", ["[]", "null"])
def test_a_claim_body_that_is_not_an_object_is_400(client, premium, body) -> None:
    res = client.post("/api/handles", body, content_type="application/json")
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.parametrize("body", ["[]", "null"])
def test_a_point_body_that_is_not_an_object_is_refused(
    client,
    premium,
    fake_chain,
    body,
) -> None:
    _row()
    res = client.patch("/api/handles/kaxline", body, content_type="application/json")
    assert res.status_code == status.HTTP_422_UNPROCESSABLE_ENTITY
    assert fake_chain.calls == []
