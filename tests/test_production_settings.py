"""config.settings.production, imported in a fresh interpreter: when it refuses to load,
and what it derives from the deploy's environment.

The rest of the suite runs under config.settings.test."""

import os
import subprocess
import sys
from pathlib import Path

import pytest
from django.conf import settings

# The least the module needs to import, not what a deploy needs
# (scripts/required-django-env).
PRODUCTION_ENV = {
    "DJANGO_SECRET_KEY": "x" * 50,
    "DJANGO_ADMIN_URL": "admin/",
    "MAILGUN_API_KEY": "key",
    "MAILGUN_DOMAIN": "mg.example.com",
    "REDIS_URL": "redis://redis:6379/0",
    "DATABASE_URL": "postgres://u:p@postgres:5432/db",
    "SENTRY_DSN": "",
}


def _load_production(
    code: str = "import config.settings.production",
    **extra: str,
) -> subprocess.CompletedProcess[str]:
    """Import config.settings.production in a fresh interpreter with a clean env."""
    env = {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(Path(settings.BASE_DIR)),
        **PRODUCTION_ENV,
        **extra,
    }
    return subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=settings.BASE_DIR,
        check=False,
    )


def test_production_loads_without_the_signer_by_default() -> None:
    result = _load_production()
    assert result.returncode == 0, result.stderr


def test_production_refuses_a_required_signer_that_is_unset() -> None:
    result = _load_production(KEY_SIGNER_REQUIRED="true")
    assert result.returncode != 0
    assert "ImproperlyConfigured" in result.stderr
    assert "KEY_SIGNER_URL" in result.stderr


def test_production_loads_with_a_required_signer_that_is_set() -> None:
    result = _load_production(
        KEY_SIGNER_REQUIRED="true",
        KEY_SIGNER_URL="https://signer.example.com/",
        KEY_SIGNER_REGION="eu-west-1",
        KEY_SIGNER_CREATE_ACCESS_KEY_ID="AKIDEXAMPLE",
        KEY_SIGNER_CREATE_SECRET_ACCESS_KEY="secret",  # noqa: S106
    )
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize(
    ("extra", "expected"),
    [
        ({}, "production"),
        ({"PERMAPRESS_ENV": "staging"}, "staging"),
        ({"PERMAPRESS_ENV": "staging", "SENTRY_ENVIRONMENT": "drill"}, "drill"),
    ],
)
def test_sentry_files_errors_under_the_deploys_environment(
    extra: dict[str, str],
    expected: str,
) -> None:
    result = _load_production(
        "import config.settings.production, sentry_sdk;"
        "print(sentry_sdk.get_client().options['environment'])",
        **extra,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == expected
