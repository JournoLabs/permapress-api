from __future__ import annotations

import pytest
from django.utils import timezone

from permapress_api.handles import rules
from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleReservation


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ("ab", rules.TOO_SHORT),
        ("a" * 31, rules.TOO_LONG),
        ("kax line", rules.NOT_ALLOWED),
        ("kax_line", rules.NOT_ALLOWED),
        ("kaxlíne", rules.NOT_ALLOWED),
        ("", rules.NOT_ALLOWED),
        ("kax\n", rules.NOT_ALLOWED),
        ("-kax", rules.EDGE_HYPHEN),
        ("kax-", rules.EDGE_HYPHEN),
        ("kax--line", rules.DOUBLE_HYPHEN),
        ("kaxline-dc853e28", rules.TRUNC_TAIL),
    ],
)
def test_invalid(raw: str, reason: str) -> None:
    assert rules.invalid_reason(rules.normalize(raw)) == reason


@pytest.mark.parametrize(
    "raw",
    [
        "kax",
        "a" * 30,
        "kax-line",
        "k4x",
        "kaxline-dc853e2",
        "kaxline-dc853e2g",
        "kaxlinedc853e28",
    ],
)
def test_valid(raw: str) -> None:
    assert rules.invalid_reason(raw) is None


@pytest.mark.django_db
def test_check_lowercases_as_typed() -> None:
    assert rules.check("KaxLine").as_json() == {
        "handle": "kaxline",
        "answer": "available",
        "reason": None,
    }


@pytest.mark.django_db
@pytest.mark.parametrize(
    "raw",
    ["about", "Settings", "check", "permapress", "perma-press", "my-permapress-page"],
)
def test_reserved(raw: str) -> None:
    answer = rules.check(raw)
    assert answer.answer == "reserved"
    assert answer.reason == rules.NOT_AVAILABLE


@pytest.mark.django_db
def test_reservation_rows_are_reserved_lowercased() -> None:
    HandleReservation.objects.create(handle=" Acme ", reason="Trademark claim")
    assert rules.check("acme").answer == "reserved"


@pytest.mark.django_db
def test_retired_handle_is_still_taken() -> None:
    Handle.objects.create(
        handle="kaxline",
        wallet_address="0x" + "1" * 40,
        seed_uid="0x" + "a" * 64,
        schema="identity",
        retired_at=timezone.now(),
    )
    assert rules.check("KAXLINE").as_json() == {
        "handle": "kaxline",
        "answer": "taken",
        "reason": rules.TAKEN,
    }
