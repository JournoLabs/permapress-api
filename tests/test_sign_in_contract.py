"""What every ``/api/`` route answers to each kind of token (SPA contract).

``sign_in_contract/`` holds the answers, one file to a scenario, recorded before the
views moved onto the bases in ``billing/auth.py``. A refusal is recorded with its exact
body, a success with its status and top-level keys. Requests carry an empty JSON object,
or a body that isn't JSON, so an answer shows which check comes first.

After a deliberate change, or to add a route, record it again and read the diff::

    docker compose -f docker-compose.local.yml run --rm -e RECORD_SIGN_IN_CONTRACT=1 \
        django pytest tests/test_sign_in_contract.py
"""

from __future__ import annotations

import json
import os
import re
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING
from typing import Any

import jwt
import pytest
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.beta.jwt_utils import sign_beta_jwt
from permapress_api.beta.services import create_invite
from permapress_api.billing.auth import SignedInAPIView
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.testers.models import Tester
from permapress_api.users.tests.factories import UserFactory
from tests.api_routes import api_routes

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.django_db

CONTRACTS = Path(__file__).parent / "sign_in_contract"
RECORD = bool(os.environ.get("RECORD_SIGN_IN_CONTRACT"))

WALLET = "0x00000000000000000000000000000000000000a1"
ACCESS_OFF = "0x00000000000000000000000000000000000000b2"
METHODS = ("get", "head", "post", "put", "patch", "delete", "options")
WITH_BODY = ("post", "put", "patch")
MALFORMED = "{"
ERROR = 400
SERVER_ERROR = 500

# name: environment, Premium, tester
SCENARIOS = {
    "production": ("production", False, False),
    "production-tester": ("production", True, True),
    "staging-no-premium": ("staging", False, False),
    "staging-premium": ("staging", True, False),
}

# A body where an empty one would reach a sidecar.
BODIES: dict[str, dict[str, Any]] = {
    "api/auto-publish/pipelines/<str:pipeline_id>/test": {"itemIndex": "first"},
}


@pytest.fixture
def tokens(settings) -> dict[str, str | None]:
    staff = UserFactory.create(is_staff=True)
    left = UserFactory.create(is_staff=False)
    invite, _code = create_invite(label="contract")
    SupportAccess.objects.create(
        wallet_address=WALLET,
        enabled=True,
        can_create=True,
        can_turn_on=False,
    )
    SupportAccess.objects.create(wallet_address=ACCESS_OFF, enabled=False)
    owner = sign_billing_jwt(WALLET)
    claims = jwt.decode(owner, options={"verify_signature": False})
    claims["exp"] = timezone.now() - timedelta(minutes=1)
    return {
        "none": None,
        "invalid": "not-a-jwt",
        "expired": jwt.encode(claims, settings.BILLING_JWT_SECRET, algorithm="HS256"),
        "owner": owner,
        "support": sign_support_token(staff_user_id=staff.pk, wallet=WALLET),
        "support, access off": sign_support_token(
            staff_user_id=staff.pk,
            wallet=ACCESS_OFF,
        ),
        "support, not staff": sign_support_token(staff_user_id=left.pk, wallet=WALLET),
        "beta": sign_beta_jwt(invite.id),
    }


@pytest.fixture
def ids() -> dict[str, Any]:
    pipeline = FeedPipeline.objects.create(
        wallet_address=WALLET,
        publication_seed_uid="pub-uid",
        feed_url="https://saltline.example/rss",
        mapping_document={"version": 1, "sourceKind": "rss", "mappings": []},
        enabled=False,
    )
    run = FeedItemRun.objects.create(pipeline=pipeline, item_key="item-1")
    update = FeedItemUpdate.objects.create(run=run)
    migration = Migration.objects.create(
        wallet_address=WALLET,
        publication_seed_uid="pub-uid",
        source_url="https://saltline.example/",
        scope="saltline.example/",
    )
    link = FeedLink.objects.create(
        wallet_address=WALLET,
        publication_seed_uid="pub-uid",
        feed_url="https://saltline.example/rss",
        site="https://saltline.example/",
    )
    return {
        "pipeline_id": pipeline.pk,
        "link_id": link.pk,
        "run_id": run.pk,
        "update_id": update.pk,
        "migration_id": migration.pk,
        "removal_id": 1,
        "request_id": 1,
        "handle": "saltline",
        "token": "no-such-token",
    }


def _answer(res, method: str) -> str:
    text = str(res.status_code)
    if res.headers.get("WWW-Authenticate"):
        text += f" [{res.headers['WWW-Authenticate']}]"
    if method in ("head", "options") or not res.content:
        return text
    if "json" not in res.headers.get("Content-Type", ""):
        return f"{text} {res.headers.get('Content-Type')}"
    body = res.json()
    if "JSON parse error" in str(body):
        return f"{text} JSON parse error"  # the rest is Python's wording
    if res.status_code >= ERROR:
        return f"{text} {json.dumps(body, sort_keys=True)}"
    return f"{text} keys: {', '.join(sorted(body))}"


# One client for every request: each new one builds the middleware again.
client = APIClient(raise_request_exception=False)


def _ask(path: str, method: str, token: str | None, body: str) -> str:
    client.credentials(**({"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}))
    # Throttles count in the cache, and one request's writes must not reach the next.
    cache.clear()
    with transaction.atomic():
        res = client.generic(
            method.upper(),
            path,
            body if method in WITH_BODY else "",
            content_type="application/json",
        )
        answer = _answer(res, method)
        transaction.set_rollback(True)
    return answer


def _group(answers: dict[str, str]) -> dict[str, str]:
    """``{answer: "token; token"}``, so the file shows each answer once."""
    if len(set(answers.values())) == 1:
        return {next(iter(answers.values())): "every token"}
    grouped: dict[str, list[str]] = {}
    for name, answer in answers.items():
        grouped.setdefault(answer, []).append(name)
    return {answer: "; ".join(names) for answer, names in grouped.items()}


def _dump(answers: dict[str, Any]) -> str:
    """JSON with one line to a request, so a diff names what changed."""
    routes = [
        f"{json.dumps(route)}: {{\n"
        + ",\n".join(f"  {json.dumps(m)}: {json.dumps(a)}" for m, a in asked.items())
        + "\n}"
        for route, asked in answers.items()
    ]
    return "{\n" + ",\n".join(routes) + "\n}\n"


def _ask_route(
    route: str,
    view: Any,
    ids: dict[str, Any],
    tokens: dict[str, str | None],
) -> dict[str, dict[str, str]]:
    path = "/" + re.sub(r"<(?:\w+:)?(\w+)>", lambda m: str(ids[m[1]]), route)
    body = json.dumps(BODIES.get(route, {}))
    asked: dict[str, dict[str, str]] = {}
    for method in METHODS:
        has_handler = hasattr(view, "get" if method == "head" else method)
        if method == "options" or not has_handler:
            asked[f"{method.upper()}, no handler"] = _group(
                {
                    name: _ask(path, method, tokens[name], body)
                    for name in ("none", "owner", "support")
                },
            )
            continue
        asked[method.upper()] = _group(
            {name: _ask(path, method, token, body) for name, token in tokens.items()},
        )
        if method in WITH_BODY:
            asked[f"{method.upper()}, not JSON"] = _group(
                {
                    name: _ask(path, method, tokens[name], MALFORMED)
                    for name in ("none", "invalid", "owner", "support")
                },
            )
    return asked


@pytest.fixture
def ask_all(settings, tokens, ids) -> Callable[[str], dict[str, Any]]:
    def ask(scenario: str) -> dict[str, Any]:
        environment, premium, tester = SCENARIOS[scenario]
        settings.PERMAPRESS_ENV = environment
        if premium:
            # No Stripe customer: nothing here may call Stripe.
            Subscription.objects.create(
                wallet_address=WALLET,
                stripe_customer_id="",
                status="active",
                updated_at=1,
            )
        if tester:
            Tester.objects.create(wallet_address=WALLET, features=["handles"])
        return {r.path: _ask_route(r.path, r.view, ids, tokens) for r in api_routes()}

    return ask


def _open_without_a_token(answers: dict[str, Any]) -> list[str]:
    """Signed-in handlers that don't refuse a request with no token."""
    signed_in = {
        r.path for r in api_routes() if r.view and issubclass(r.view, SignedInAPIView)
    }
    return [
        f"{request} /{route}: {answer}"
        for route in signed_in
        for request, grouped in answers[route].items()
        if "no handler" not in request
        for answer, names in grouped.items()
        if {"none", "every token"} & set(names.split("; "))
        if not ERROR <= int(answer[:3]) < SERVER_ERROR
    ]


@pytest.mark.parametrize("scenario", SCENARIOS)
def test_answers_are_unchanged(scenario: str, ask_all) -> None:
    contract = CONTRACTS / f"{scenario}.json"
    answers = ask_all(scenario)
    # Before recording, so a view that lets anyone in can't be recorded as it is.
    assert not _open_without_a_token(answers)
    if RECORD:
        contract.write_text(_dump(answers))
        return
    recorded = json.loads(contract.read_text())
    assert recorded.keys() == answers.keys(), "record the new or removed routes"
    changed = {r: answers[r] for r in recorded if answers[r] != recorded[r]}
    assert not changed
