import pytest

from permapress_api import features
from permapress_api.billing.views import capabilities
from permapress_api.features import feature_on
from permapress_api.features import feature_served
from permapress_api.features import tester_features as ticked_here
from permapress_api.testers.models import Tester

pytestmark = pytest.mark.django_db

W = "0x" + "ab" * 20
MIXED = "0x" + "AB" * 20


@pytest.fixture
def flags(monkeypatch):
    flags = {"x": {"on": ["staging"], "testers": ["production"]}}
    monkeypatch.setattr(features, "_flags", lambda: flags)
    return flags


def test_on_is_on_for_everyone(settings, flags) -> None:
    settings.PERMAPRESS_ENV = "staging"
    Tester.objects.create(wallet_address=W, features=["x"])
    assert feature_on("x")
    assert feature_on("x", "0xanything")
    assert feature_served("x")
    assert ticked_here(W) == []


def test_testers_without_a_row_is_off(settings, flags) -> None:
    settings.PERMAPRESS_ENV = "production"
    assert not feature_on("x", W)
    assert not feature_on("x")
    assert feature_served("x")
    assert ticked_here(W) == []


def test_testers_with_a_row_is_on_whatever_the_case(settings, flags) -> None:
    settings.PERMAPRESS_ENV = "production"
    Tester.objects.create(wallet_address=W, features=["x"])
    assert feature_on("x", MIXED)
    assert feature_on("x", W)
    assert not feature_on("x")
    assert ticked_here(W) == ["x"]
    assert ticked_here(MIXED) == ["x"]


def test_a_row_for_another_flag_is_off(settings, flags) -> None:
    settings.PERMAPRESS_ENV = "production"
    flags["y"] = {"on": ["staging"], "testers": ["production"]}
    Tester.objects.create(wallet_address=W, features=["y"])
    assert not feature_on("x", W)
    assert ticked_here(W) == ["y"]


def test_names_gone_from_the_file_are_ignored(settings, flags) -> None:
    settings.PERMAPRESS_ENV = "production"
    Tester.objects.create(wallet_address=W, features=["gone", "x"])
    assert ticked_here(W) == ["x"]
    assert feature_on("x", W)


def test_without_testers_served_is_on(settings, flags) -> None:
    flags["y"] = {"on": ["staging"]}
    for env in ("development", "staging", "production"):
        settings.PERMAPRESS_ENV = env
        assert feature_served("y") == feature_on("y")


def test_capabilities_lists_a_tester_only_feature(settings, monkeypatch) -> None:
    flags = {
        "handles": {"on": ["staging"], "testers": ["production"]},
        "owner-removes-key": {"on": ["staging"]},
        "archive-migration": {"on": ["staging"]},
        "feed-item-updates": {"on": ["staging"]},
        "stand-ins": {"on": ["staging"]},
        "feed-link-back": {"on": ["staging"]},
        "publish-allowance": {"on": ["staging"]},
    }
    monkeypatch.setattr(features, "_flags", lambda: flags)
    settings.PERMAPRESS_ENV = "production"
    assert "handles" in capabilities()
    assert "keys-to-remove" not in capabilities()
