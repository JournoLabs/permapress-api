"""Two requests for one handle at once: the second decides on what the first left.

SQLite has no row locks, so each test commits the other request's change at the point
where a second request could still be holding what it read before the lock."""

from __future__ import annotations

import pytest
from django.utils import timezone
from rest_framework import status

from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles import views
from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleChange
from permapress_api.handles.tests.conftest import WALLET
from permapress_api.handles.tests.conftest import uid

pytestmark = pytest.mark.django_db

STRANGER = "0x00000000000000000000000000000000000000c3"


@pytest.fixture
def handle(fake_chain) -> Handle:
    for n in range(1, 4):
        fake_chain.attest(uid(n))
    return Handle.objects.create(
        handle="kaxline",
        wallet_address=WALLET,
        seed_uid=uid(1),
        schema="publication",
    )


@pytest.fixture
def before_the_lock(monkeypatch):
    """Runs ``change`` after PATCH's last chain read, which is of the current page."""

    def arrange(change) -> None:
        real = chain.check_target
        calls = []

        def check_target(wallet, seed_uid):
            calls.append(seed_uid)
            if len(calls) == 2:  # noqa: PLR2004
                change()
            return real(wallet, seed_uid)

        monkeypatch.setattr(chain, "check_target", check_target)

    return arrange


@pytest.fixture
def while_reading(monkeypatch):
    """Runs ``change`` as the view reads the row. A read with the lock waits for the
    other request and sees its change; one without returns the row as it was."""

    def arrange(change) -> None:
        real = views._owned  # noqa: SLF001

        def owned(wallet, raw, **kwargs):
            row = real(wallet, raw)
            change()
            return real(wallet, raw, **kwargs) if kwargs.get("lock") else row

        monkeypatch.setattr(views, "_owned", owned)

    return arrange


def _patch(client, n: int):
    return client.patch("/api/handles/kaxline", {"seedUid": uid(n)}, format="json")


def _move(to: int) -> None:
    row = Handle.objects.get(pk="kaxline")
    HandleChange.objects.create(
        handle=row,
        from_seed_uid=row.seed_uid,
        to_seed_uid=uid(to),
    )
    Handle.objects.filter(pk="kaxline").update(seed_uid=uid(to))


def _retire() -> None:
    Handle.objects.filter(pk="kaxline").update(retired_at=timezone.now())


def _delete() -> None:
    Handle.objects.filter(pk="kaxline").delete()


def test_a_repeated_patch_spends_one_change(client, handle, before_the_lock) -> None:
    before_the_lock(lambda: _move(2))
    res = _patch(client, 2)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["seedUid"] == uid(2)
    assert res.json()["changesLeft"] == rules.CHANGES_PER_YEAR - 1
    assert HandleChange.objects.count() == 1


def test_a_repeated_undo_spends_no_change(client, handle, before_the_lock) -> None:
    _move(2)

    def undo() -> None:
        HandleChange.objects.update(counted=False)
        Handle.objects.filter(pk="kaxline").update(seed_uid=uid(1))

    before_the_lock(undo)
    res = _patch(client, 1)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["changesLeft"] == rules.CHANGES_PER_YEAR


def test_a_patch_after_a_retire_is_refused(client, handle, before_the_lock) -> None:
    before_the_lock(_retire)
    res = _patch(client, 2)
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "retired"
    assert Handle.objects.get(pk="kaxline").seed_uid == uid(1)
    assert not HandleChange.objects.exists()


def test_a_move_from_a_page_that_wasnt_checked_counts(
    client,
    handle,
    fake_chain,
    before_the_lock,
) -> None:
    # Page 1 went away, so leaving it is free; by the lock the handle opens page 3.
    fake_chain.attest(uid(1), revoked_at=1_700_000_100)
    before_the_lock(lambda: _move(3))
    res = _patch(client, 2)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["changesLeft"] == rules.CHANGES_PER_YEAR - 2


def test_a_patch_after_an_undone_claim_is_404(client, handle, before_the_lock) -> None:
    def taken_by_another_wallet() -> None:
        Handle.objects.filter(pk="kaxline").update(wallet_address=STRANGER)

    before_the_lock(taken_by_another_wallet)
    assert _patch(client, 2).status_code == status.HTTP_404_NOT_FOUND
    assert Handle.objects.get(pk="kaxline").seed_uid == uid(1)


def test_an_undo_after_a_retire_is_refused(client, handle, while_reading) -> None:
    while_reading(_retire)
    res = client.delete("/api/handles/kaxline")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "retired"
    assert Handle.objects.filter(pk="kaxline").exists()


def test_a_retire_after_an_undo_is_404(client, handle, while_reading) -> None:
    while_reading(_delete)
    res = client.post("/api/handles/kaxline/retire")
    assert res.status_code == status.HTTP_404_NOT_FOUND


def test_a_repeated_retire_keeps_the_first_date(client, handle, while_reading) -> None:
    while_reading(_retire)
    res = client.post("/api/handles/kaxline/retire")
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "retired"
