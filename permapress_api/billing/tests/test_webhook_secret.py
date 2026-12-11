from __future__ import annotations

import os
import time
from typing import TYPE_CHECKING

import pytest

from permapress_api.billing import services

if TYPE_CHECKING:
    from pathlib import Path

SETTINGS_SECRET = "whsec_from_settings"  # noqa: S105


@pytest.fixture(autouse=True)
def _clear_secret_cache() -> None:
    services.clear_webhook_secret_cache()
    yield
    services.clear_webhook_secret_cache()


def test_resolve_webhook_secret_falls_back_to_settings(
    settings,
    tmp_path: Path,
) -> None:
    settings.STRIPE_WEBHOOK_SECRET = SETTINGS_SECRET
    settings.STRIPE_WEBHOOK_SECRET_FILE = ""
    assert services.resolve_stripe_webhook_secret() == SETTINGS_SECRET

    missing = tmp_path / "missing_secret"
    settings.STRIPE_WEBHOOK_SECRET_FILE = str(missing)
    assert services.resolve_stripe_webhook_secret() == SETTINGS_SECRET


def test_resolve_webhook_secret_prefers_file(settings, tmp_path: Path) -> None:
    settings.STRIPE_WEBHOOK_SECRET = SETTINGS_SECRET
    secret_file = tmp_path / "webhook_secret"
    secret_file.write_text("whsec_from_file\n", encoding="utf-8")
    settings.STRIPE_WEBHOOK_SECRET_FILE = str(secret_file)
    assert services.resolve_stripe_webhook_secret() == "whsec_from_file"


def test_resolve_webhook_secret_reloads_on_mtime_change(
    settings,
    tmp_path: Path,
) -> None:
    settings.STRIPE_WEBHOOK_SECRET = SETTINGS_SECRET
    secret_file = tmp_path / "webhook_secret"
    secret_file.write_text("whsec_first", encoding="utf-8")
    settings.STRIPE_WEBHOOK_SECRET_FILE = str(secret_file)

    assert services.resolve_stripe_webhook_secret() == "whsec_first"

    secret_file.write_text("whsec_second", encoding="utf-8")
    # Ensure mtime advances even on coarse filesystems.
    new_mtime = time.time() + 2
    os.utime(secret_file, (new_mtime, new_mtime))

    assert services.resolve_stripe_webhook_secret() == "whsec_second"


def test_resolve_webhook_secret_ignores_empty_file(
    settings,
    tmp_path: Path,
) -> None:
    settings.STRIPE_WEBHOOK_SECRET = SETTINGS_SECRET
    secret_file = tmp_path / "webhook_secret"
    secret_file.write_text("   \n", encoding="utf-8")
    settings.STRIPE_WEBHOOK_SECRET_FILE = str(secret_file)
    assert services.resolve_stripe_webhook_secret() == SETTINGS_SECRET
