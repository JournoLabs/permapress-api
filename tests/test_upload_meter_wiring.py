"""The gateway proxy's uncharged port is for our own containers (permapress 0354)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).parent.parent


@pytest.mark.parametrize("environment", ["local", "production"])
def test_the_uncharged_port_is_not_public(environment: str) -> None:
    services = yaml.safe_load(
        (ROOT / f"docker-compose.{environment}.yml").read_text(),
    )["services"]
    proxy = services["seed-gateway-proxy"]
    env = proxy["environment"]
    internal = env["SEED_GATEWAY_INTERNAL_PORT"]

    assert internal != env["SEED_GATEWAY_PROXY_PORT"]
    routed = [label for label in proxy["labels"] if "server.port=" in label]
    assert [r.split("=")[-1] for r in routed] == [env["SEED_GATEWAY_PROXY_PORT"]]
    # Published ports reach past Traefik.
    assert "ports" not in proxy
    # feed-publish has no pass.
    assert (
        f":{internal}/"
        in services["feed-publish"]["environment"]["SEED_GATEWAY_PROXY_URL"]
    )


def test_production_names_a_host_django_allows() -> None:
    text = (ROOT / "docker-compose.production.yml").read_text()
    proxy = yaml.safe_load(text)["services"]["seed-gateway-proxy"]
    assert proxy["environment"]["UPLOAD_METER_HOST"] == "api.${PERMAPRESS_DOMAIN}"


def test_the_meter_calls_the_port_django_listens_on() -> None:
    """On any other, the proxy answers every upload with a 503."""
    services = yaml.safe_load((ROOT / "docker-compose.local.yml").read_text())[
        "services"
    ]
    port = next(
        label.split("=")[-1]
        for label in services["django"]["labels"]
        if "services.django.loadbalancer.server.port=" in label
    )
    local = services["seed-gateway-proxy"]["environment"]["UPLOAD_METER_URL"]
    assert local == f"http://django:{port}/internal/uploads"

    # Production has no such label here, so read what gunicorn binds.
    start = (ROOT / "compose/production/django/start").read_text()
    bind = start.split("--bind 0.0.0.0:")[1].split()[0]
    production = yaml.safe_load((ROOT / "docker-compose.production.yml").read_text())
    proxy = production["services"]["seed-gateway-proxy"]
    assert proxy["environment"]["UPLOAD_METER_URL"] == (
        f"http://django:{bind}/internal/uploads"
    )


@pytest.mark.parametrize("environment", ["local", "production"])
def test_the_gateway_is_limited_by_the_visitors_address(environment: str) -> None:
    services = yaml.safe_load(
        (ROOT / f"docker-compose.{environment}.yml").read_text(),
    )["services"]
    labels = dict(
        label.split("=", 1) for label in services["seed-gateway-proxy"]["labels"]
    )
    http = "traefik.http"
    assert labels[f"{http}.routers.seed-gateway.middlewares"] == (
        "seed-gateway-rate,seed-gateway-inflight"
    )
    rate = f"{http}.middlewares.seed-gateway-rate.ratelimit"
    assert labels[f"{rate}.average"] == "20"
    assert labels[f"{rate}.period"] == "1s"
    assert labels[f"{rate}.burst"] == "100"
    # Without a criterion Traefik counts by host here, so everyone would share the 100.
    inflight = f"{http}.middlewares.seed-gateway-inflight.inflightreq"
    assert labels[f"{inflight}.amount"] == "100"
    assert labels[f"{inflight}.sourcecriterion.ipstrategy.depth"] == "0"
    # Django's callers are mostly Vercel: a limit per address there stops everyone.
    for name in services:
        for label in services[name].get("labels", []):
            if "seed-gateway-rate" in label or "seed-gateway-inflight" in label:
                assert name == "seed-gateway-proxy"


@pytest.mark.parametrize(
    ("environment", "host"),
    [("local", "api.local.permapress.xyz"), ("production", "api.${PERMAPRESS_DOMAIN}")],
)
def test_the_reader_has_its_own_gateway_route(environment: str, host: str) -> None:
    services = yaml.safe_load(
        (ROOT / f"docker-compose.{environment}.yml").read_text(),
    )["services"]
    labels = dict(
        label.split("=", 1) for label in services["seed-gateway-proxy"]["labels"]
    )
    http = "traefik.http"
    router = f"{http}.routers.reader-gateway"
    assert labels[f"{router}.rule"] == (
        f"Host(`{host}`) && PathPrefix(`/api/reader-gateway`)"
    )
    assert labels[f"{router}.priority"] == "100"
    public = f"{http}.routers.seed-gateway"
    for setting in ("entrypoints", "tls.certresolver"):
        assert labels.get(f"{router}.{setting}") == labels.get(f"{public}.{setting}")
    # With two routers on a container, Traefik doesn't pick the service itself.
    assert labels[f"{router}.service"] == "seed-gateway"
    assert labels[f"{public}.service"] == "seed-gateway"
    assert labels[f"{router}.middlewares"] == (
        "reader-gateway-rate,reader-gateway-inflight"
    )
    rate = f"{http}.middlewares.reader-gateway-rate.ratelimit"
    assert labels[f"{rate}.average"] == "200"
    assert labels[f"{rate}.period"] == "1s"
    assert labels[f"{rate}.burst"] == "1000"
    inflight = f"{http}.middlewares.reader-gateway-inflight.inflightreq"
    assert labels[f"{inflight}.amount"] == "300"
    assert labels[f"{inflight}.sourcecriterion.ipstrategy.depth"] == "0"
