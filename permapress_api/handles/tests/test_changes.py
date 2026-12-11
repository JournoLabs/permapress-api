"""Three changes of page per handle in any 365 days (permapress 0303)."""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone
from rest_framework import status

from permapress_api.handles import rules
from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleChange
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import uid

pytestmark = pytest.mark.django_db


@pytest.fixture
def pages(fake_chain):
    for n in range(1, 8):
        fake_chain.attest(uid(n))
    return fake_chain


@pytest.fixture
def handle(db) -> Handle:
    return Handle.objects.create(
        handle="kaxline",
        wallet_address=WALLET,
        seed_uid=uid(1),
        schema="publication",
        kind="bought",
    )


def _point(client, n: int):
    return client.patch("/api/handles/kaxline", {"seedUid": uid(n)}, format="json")


def _past_change(handle: Handle, days: int, n: int = 9) -> None:
    HandleChange.objects.create(
        handle=handle,
        changed_at=timezone.now() - timedelta(days=days),
        from_seed_uid=uid(n),
        to_seed_uid=uid(n + 1),
    )


def test_three_changes_then_none(client, pages, handle) -> None:
    for n, left in ((2, 2), (3, 1), (4, 0)):
        res = _point(client, n)
        assert res.status_code == status.HTTP_200_OK
        assert res.json()["changesLeft"] == left
    res = _point(client, 5)
    assert res.status_code == status.HTTP_409_CONFLICT
    body = res.json()
    assert body["error"] == "no_changes_left"
    assert body["nextChangeOn"] is not None
    assert Handle.objects.get(pk="kaxline").seed_uid == uid(4)


def test_the_year_is_rolling(client, pages, handle) -> None:
    _past_change(handle, days=366)
    _past_change(handle, days=200)
    _past_change(handle, days=100)
    assert _point(client, 2).json()["changesLeft"] == 0
    res = client.get("/api/handles").json()["handles"][0]
    assert res["changesLeft"] == 0
    # The oldest change inside the year, plus a year.
    opens = timezone.now() - timedelta(days=200) + timedelta(days=365)
    assert res["nextChangeOn"][:10] == opens.date().isoformat()


def test_undo_of_a_change_doesnt_count(client, pages, handle) -> None:
    _point(client, 2)
    _point(client, 3)
    res = _point(client, 4)
    assert res.json()["changesLeft"] == 0
    # The toast's Undo puts the last page back inside its minute.
    res = _point(client, 3)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["changesLeft"] == 1
    assert Handle.objects.get(pk="kaxline").seed_uid == uid(3)


def test_undo_after_its_minute_is_a_change(client, pages, handle) -> None:
    _point(client, 2)
    HandleChange.objects.update(changed_at=timezone.now() - timedelta(seconds=61))
    assert _point(client, 1).json()["changesLeft"] == 1


def test_pointing_away_from_a_page_that_went_away_is_free(
    client,
    pages,
    handle,
) -> None:
    for days in (10, 20, 30):
        _past_change(handle, days=days)
    pages.attest(uid(1), revoked_at=1_700_000_100)
    res = _point(client, 2)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["changesLeft"] == 0
    assert HandleChange.objects.filter(counted=False).count() == 1


def test_pointing_at_the_same_page_changes_nothing(client, pages, handle) -> None:
    res = _point(client, 1)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["changesLeft"] == rules.CHANGES_PER_YEAR
    assert not HandleChange.objects.exists()


def test_a_new_handle_has_three_changes(client, pages, premium) -> None:
    client.post("/api/handles", {"handle": "kaxline", "seedUid": uid(1)}, format="json")
    assert (
        client.get("/api/handles").json()["handles"][0]["changesLeft"]
        == rules.CHANGES_PER_YEAR
    )
