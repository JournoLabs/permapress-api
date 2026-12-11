import json
import re
import warnings

import pytest
from django.conf import settings as django_settings

from permapress_api import features
from permapress_api.features import ENVIRONMENTS
from permapress_api.features import environment
from permapress_api.features import feature_on


def test_features_json_is_well_formed() -> None:
    with (django_settings.BASE_DIR / "features.json").open() as f:
        flags = json.load(f)
    assert isinstance(flags, dict)
    for name, flag in flags.items():
        assert re.fullmatch(r"[a-z][a-z0-9]*(-[a-z0-9]+)*", name), name
        assert set(flag) <= {"on", "testers", "decision"}, name
        assert flag["on"], name
        assert set(flag["on"]) <= set(ENVIRONMENTS), name
        testers = flag.get("testers", [])
        assert isinstance(testers, list), name
        assert set(testers) <= set(ENVIRONMENTS), name
        assert not set(testers) & set(flag["on"]), name
        assert re.fullmatch(r"\d{4}", flag.get("decision", "0000")), name
        if set(flag["on"]) == set(ENVIRONMENTS):
            warnings.warn(
                f"{name} is on everywhere: remove the flag and its checks (0291)",
                stacklevel=1,
            )


@pytest.mark.parametrize(
    ("named", "debug", "expected"),
    [
        ("staging", False, "staging"),
        ("production", True, "production"),
        (" staging ", False, "staging"),
        ("qa", True, "production"),
        ("", True, "development"),
        ("", False, "production"),
    ],
)
def test_environment(settings, named: str, debug: bool, expected: str) -> None:  # noqa: FBT001
    settings.PERMAPRESS_ENV = named
    settings.DEBUG = debug
    assert environment() == expected


def test_feature_on(settings, monkeypatch) -> None:
    monkeypatch.setattr(features, "_flags", lambda: {"x": {"on": ["staging"]}})
    settings.PERMAPRESS_ENV = "staging"
    assert feature_on("x")
    settings.PERMAPRESS_ENV = "production"
    assert not feature_on("x")
    with pytest.raises(KeyError):
        feature_on("unknown")
