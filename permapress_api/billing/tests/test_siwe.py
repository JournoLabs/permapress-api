"""Reading a wallet's personal_sign signature, and sign-in when it can't be read."""

from __future__ import annotations

import pytest
from eth_account import Account
from eth_account.messages import encode_defunct
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.billing.siwe import generate_login_payload
from permapress_api.billing.siwe import recover_personal_signer

UNREADABLE = [
    "not hex",
    "0x",
    "0x00",
    "0x" + "11" * 64,
    "0x" + "11" * 64 + "63",  # v = 99
    "0x" + "00" * 64 + "1b",  # r = s = 0
    "0x" + "ff" * 64 + "1b",  # r and s past the curve order
]


def test_recovers_the_signer_lowercased() -> None:
    account = Account.create()
    signed = account.sign_message(encode_defunct(text="hello"))
    signer = recover_personal_signer("hello", signed.signature.to_0x_hex())
    assert signer == account.address.lower()


@pytest.mark.parametrize("signature", UNREADABLE)
def test_an_unreadable_signature_has_no_signer(signature: str) -> None:
    assert recover_personal_signer("hello", signature) is None


@pytest.mark.django_db
@pytest.mark.parametrize("signature", UNREADABLE)
def test_sign_in_refuses_an_unreadable_signature(signature: str) -> None:
    payload = generate_login_payload(Account.create().address)
    res = APIClient().post(
        "/api/auth/login",
        {"payload": payload, "signature": signature},
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert res.json() == {"error": "Invalid signature"}


@pytest.mark.django_db
def test_sign_in_refuses_a_payload_missing_a_field() -> None:
    payload = generate_login_payload(Account.create().address)
    del payload["nonce"]
    res = APIClient().post(
        "/api/auth/login",
        {"payload": payload, "signature": "0x00"},
        format="json",
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
