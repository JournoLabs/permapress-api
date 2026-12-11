"""Features that ship dark (permapress 0291).

``features.json`` at the repo root names each flagged feature and the environments it
is on in; it is off everywhere else. A dark API feature is a capability ``/health``
lists only where its flag is on, and its views answer 404 where it is off.

A flag may also list ``testers``: environments where it is on only for the wallets
staff tick it for in Django Admin (permapress 0305).
"""

from __future__ import annotations

import json
from functools import cache

from django.conf import settings

ENVIRONMENTS = ("development", "staging", "production")


def environment() -> str:
    """Where this deployment runs. Unknown is production: it shows no dark features."""
    named = settings.PERMAPRESS_ENV.strip()
    if named:
        return named if named in ENVIRONMENTS else "production"
    return "development" if settings.DEBUG else "production"


@cache
def _flags() -> dict[str, dict]:
    with (settings.BASE_DIR / "features.json").open() as f:
        return json.load(f)


def feature_on(name: str, wallet: str | None = None) -> bool:
    """Whether ``name`` is on here, for ``wallet`` if given.

    Where this environment is in the flag's ``testers``, it is on only for a wallet
    with a Tester row that ticks ``name``; with no wallet it is off. An unknown name
    is a bug, not a dark feature.
    """
    flag = _flags()[name]
    here = environment()
    if here in flag["on"]:
        return True
    if not wallet or here not in flag.get("testers", ()):
        return False
    ticked = _ticked(wallet)
    return ticked is not None and name in ticked


def feature_served(name: str) -> bool:
    """Whether ``name`` is on here for anyone: everyone, or testers only."""
    flag = _flags()[name]
    here = environment()
    return here in flag["on"] or here in flag.get("testers", ())


def tester_features(wallet: str) -> list[str]:
    """The tester-only flags here that ``wallet``'s Tester row ticks.

    Flags on for everyone here aren't listed, and names ticked but since removed
    from features.json are ignored.
    """
    ticked = _ticked(wallet)
    if not ticked:
        return []
    here = environment()
    flags = _flags()
    return sorted(
        name
        for name in set(ticked) & flags.keys()
        if here in flags[name].get("testers", ())
    )


def _ticked(wallet: str) -> list | None:
    """The names ticked on ``wallet``'s Tester row, or None without one."""
    from permapress_api.testers.models import Tester  # noqa: PLC0415

    features = (
        Tester.objects.filter(wallet_address=wallet.lower())
        .values_list("features", flat=True)
        .first()
    )
    return features if isinstance(features, list) else None


def tester_flag_names() -> list[str]:
    """Flags that can be ticked for a tester: those with a ``testers`` list."""
    return sorted(name for name, flag in _flags().items() if flag.get("testers"))
