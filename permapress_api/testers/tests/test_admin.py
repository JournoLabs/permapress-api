import pytest

from permapress_api import features
from permapress_api.testers.admin import TesterAdminForm
from permapress_api.testers.models import Tester

pytestmark = pytest.mark.django_db

FLAGS = {"a": {"on": ["staging"]}, "b": {"on": ["staging"], "testers": ["production"]}}
WALLET = "0x" + "ab" * 20


@pytest.fixture(autouse=True)
def _flags(monkeypatch) -> None:
    monkeypatch.setattr(features, "_flags", lambda: FLAGS)


def test_form_offers_only_tester_flags() -> None:
    assert list(TesterAdminForm().fields["features"].choices) == [("b", "b")]


def test_wallet_is_lowercased_and_checked() -> None:
    mixed = WALLET.upper().replace("0X", "0x")
    form = TesterAdminForm(data={"wallet_address": mixed, "label": "Pat"})
    assert form.is_valid(), form.errors
    assert form.save().wallet_address == WALLET
    for bad in ("0x123", "abc", "0x" + "g" * 40):
        form = TesterAdminForm(data={"wallet_address": bad, "label": ""})
        assert not form.is_valid()
        assert "wallet_address" in form.errors


def test_save_drops_unknown_names() -> None:
    row = Tester.objects.create(wallet_address=WALLET, features=["gone", "b"])
    data = {"wallet_address": WALLET, "label": "", "features": ["b"]}
    form = TesterAdminForm(data=data, instance=row)
    assert form.is_valid(), form.errors
    assert form.save().features == ["b"]
    row.refresh_from_db()
    assert row.features == ["b"]


def test_str_is_label_or_wallet() -> None:
    assert str(Tester(wallet_address=WALLET)) == WALLET
    assert str(Tester(wallet_address=WALLET, label="Pat")) == "Pat"


def test_a_row_saved_outside_admin_is_lowercased() -> None:
    row = Tester.objects.create(wallet_address=" " + WALLET.upper().replace("0X", "0x"))
    row.refresh_from_db()
    assert row.wallet_address == WALLET
