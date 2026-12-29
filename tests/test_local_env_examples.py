"""The README copies compose/local/*.env.example to .envs/.local.

So they must be enough to start the stack."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
EXAMPLES = ROOT / "compose" / "local"


def _settings(name: str) -> dict[str, str]:
    lines = (EXAMPLES / name).read_text().splitlines()
    return dict(
        line.split("=", 1) for line in lines if line and not line.startswith("#")
    )


def test_the_postgres_example_sets_what_a_deploy_requires():
    required = re.findall(
        r"^[A-Z_]+$",
        (ROOT / "scripts" / "required-postgres-env").read_text(),
        re.MULTILINE,
    )
    settings = _settings("postgres.env.example")
    assert required
    assert all(settings.get(name) for name in required)


def test_the_django_example_sets_what_local_settings_require():
    assert _settings("django.env.example") == {"USE_DOCKER": "yes"}


def test_the_gateway_proxy_starts_only_on_its_profile():
    """It exits without a key or an upstream, so `just up` decides."""
    compose = yaml.safe_load((ROOT / "docker-compose.local.yml").read_text())
    assert compose["services"]["seed-gateway-proxy"]["profiles"] == ["gateway"]


def test_one_service_builds_the_local_django_image():
    """Celery and Flower run it too, so a rebuild can't leave one of them behind."""
    compose = yaml.safe_load((ROOT / "docker-compose.local.yml").read_text())
    services = compose["services"]
    image = services["django"]["image"]
    runs = {name for name, service in services.items() if service.get("image") == image}
    assert runs == {
        "django",
        "celeryworker",
        "celerypublishworker",
        "celerybeat",
        "flower",
    }
    assert [name for name in runs if "build" in services[name]] == ["django"]
