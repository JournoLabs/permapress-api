"""Support access, first release (0219, 0224): switches, support token, limits."""

from __future__ import annotations

import importlib
import uuid
from datetime import timedelta
from unittest import mock
from urllib.parse import urlsplit

import jwt
import pytest
from django.apps import apps
from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.models import SupportAccessChange
from permapress_api.auto_publish.notifications import change_lines
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.support import verify_support_token
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.billing.jwt_utils import verify_billing_jwt
from permapress_api.billing.models import Subscription
from permapress_api.billing.services import upsert_subscription
from permapress_api.users.tests.factories import UserFactory

WALLET = "0x00000000000000000000000000000000000000a1"
OTHER = "0x00000000000000000000000000000000000000b2"
MAPPING_ROWS: list[dict] = [
    {"sourceId": "rss-title", "propertyName": "title"},
    {
        "propertyName": "slug",
        "resolve": "derive",
        "derive": {"from": "title", "fallback": True},
    },
    {"sourceId": "rss-content:encoded", "propertyName": "html"},
    {
        "sourceId": "rss-creator",
        "propertyName": "authors",
        "resolve": "lookup",
        "lookup": {"entries": []},
    },
]
MAPPING = {"version": 1, "sourceKind": "rss", "mappings": MAPPING_ROWS}
CHANGED_MAPPING = {
    **MAPPING,
    "mappings": [
        {"sourceId": "rss-description", "propertyName": "title"},
        *MAPPING_ROWS[1:],
    ],
}


@pytest.fixture(autouse=True)
def readable_feed():
    """Turn on reads the feed for its baseline (0149)."""
    with mock.patch(
        "permapress_api.auto_publish.views.feed_item_keys",
        return_value=[],
    ):
        yield


def _premium(wallet: str = WALLET) -> None:
    Subscription.objects.create(
        wallet_address=wallet,
        stripe_customer_id=f"cus_{wallet[-4:]}",
        stripe_subscription_id=f"sub_{wallet[-4:]}",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )


def _access(*, enabled=True, create=True, turn_on=True, wallet=WALLET) -> SupportAccess:
    return SupportAccess.objects.create(
        wallet_address=wallet,
        enabled=enabled,
        can_create=create,
        can_turn_on=turn_on,
    )


def _pipeline(**fields: object) -> FeedPipeline:
    defaults: dict[str, object] = {
        "publication_seed_uid": "pub-uid",
        "wallet_address": WALLET,
        "feed_url": "https://saltline.example/rss",
        "mapping_document": MAPPING,
        "enabled": False,
    }
    return FeedPipeline.objects.create(**{**defaults, **fields})


def _active_grant(wallet: str = WALLET) -> None:
    PublishAutomationGrant.objects.create(
        wallet_address=wallet,
        managed_address="0x00000000000000000000000000000000000000cc",
        session_key_address="0x00000000000000000000000000000000000000dd",
        session_key_private_key_encrypted="x",
        authorization_uid="0x" + "e" * 64,
        status=PublishAutomationGrant.Status.ACTIVE,
        expires_at=timezone.now() + timedelta(days=30),
    )


@pytest.fixture
def staff_id(db) -> int:
    return UserFactory.create(is_staff=True).pk


_STAFF_ID: dict[str, int] = {}


@pytest.fixture(autouse=True)
def _remember_staff(staff_id: int):
    _STAFF_ID["id"] = staff_id
    yield
    _STAFF_ID.clear()


def _support_token(wallet: str = WALLET) -> str:
    return sign_support_token(staff_user_id=_STAFF_ID["id"], wallet=wallet)


def _call(method: str, path: str, token: str, body: dict | None = None):
    client = APIClient()
    return getattr(client, method)(
        path,
        body,
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def _body(pipeline: FeedPipeline, **over: object) -> dict:
    return {
        "feedUrl": pipeline.feed_url,
        "mappingDocument": pipeline.mapping_document,
        "enabled": pipeline.enabled,
        **over,
    }


# ---- made at the first active subscription ----------------------------------------


@pytest.mark.django_db
@pytest.mark.parametrize(("default_on", "expected"), [(False, False), (True, True)])
def test_access_is_made_at_the_first_active_subscription(
    settings,
    default_on: bool,  # noqa: FBT001
    expected: bool,  # noqa: FBT001
) -> None:
    settings.SUPPORT_ACCESS_DEFAULT_ON = default_on
    upsert_subscription(
        wallet=WALLET,
        stripe_customer_id="cus_1",
        stripe_subscription_id="sub_1",
        status="active",
        current_period_end=None,
        cancel_at_period_end=False,
    )
    access = SupportAccess.objects.get(pk=WALLET)
    assert (access.enabled, access.can_create, access.can_turn_on) == (expected,) * 3


@pytest.mark.django_db
def test_billing_never_changes_the_owners_switches(settings) -> None:
    settings.SUPPORT_ACCESS_DEFAULT_ON = True
    _access(enabled=False, create=True, turn_on=False)
    for sub_status in ("active", "canceled", "active"):
        upsert_subscription(
            wallet=WALLET,
            stripe_customer_id="cus_1",
            stripe_subscription_id="sub_1",
            status=sub_status,
            current_period_end=None,
            cancel_at_period_end=False,
        )
    access = SupportAccess.objects.get(pk=WALLET)
    assert (access.enabled, access.can_create, access.can_turn_on) == (
        False,
        True,
        False,
    )


@pytest.mark.django_db
def test_a_subscription_that_never_became_active_makes_no_row() -> None:
    upsert_subscription(
        wallet=WALLET,
        stripe_customer_id="cus_1",
        stripe_subscription_id="sub_1",
        status="incomplete",
        current_period_end=None,
        cancel_at_period_end=False,
    )
    assert not SupportAccess.objects.filter(pk=WALLET).exists()


@pytest.mark.django_db
def test_migration_gives_existing_subscribers_access_off() -> None:
    migration = importlib.import_module(
        "permapress_api.auto_publish.migrations.0006_support_access_for_existing_subscribers",
    )
    _premium(WALLET)
    _premium(OTHER)
    _access(wallet=OTHER)
    migration.create_off_rows(apps, None)
    mine = SupportAccess.objects.get(pk=WALLET)
    assert (mine.enabled, mine.can_create, mine.can_turn_on) == (False, False, False)
    assert SupportAccess.objects.get(pk=OTHER).enabled is True


# ---- the owner's switches --------------------------------------------------------


@pytest.mark.django_db
def test_owner_reads_and_changes_the_switches() -> None:
    _access(enabled=True, create=True, turn_on=True)
    token = sign_billing_jwt(WALLET)
    res = _call("get", "/api/auto-publish/support-access", token)
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["enabled"] is True

    res = _call("put", "/api/auto-publish/support-access", token, {"canTurnOn": False})
    assert res.status_code == status.HTTP_200_OK
    assert res.json() | {"updatedAt": None} == {
        "enabled": True,
        "canCreate": True,
        "canTurnOn": False,
        "updatedAt": None,
    }
    assert list(SupportAccessChange.objects.values_list("field", "value")) == [
        ("can_turn_on", False),
    ]


@pytest.mark.django_db
def test_owner_switch_values_must_be_booleans() -> None:
    _access()
    res = _call(
        "put",
        "/api/auto-publish/support-access",
        sign_billing_jwt(WALLET),
        {"enabled": "no"},
    )
    assert res.status_code == status.HTTP_400_BAD_REQUEST


@pytest.mark.django_db
def test_never_premium_has_no_switches() -> None:
    res = _call("get", "/api/auto-publish/support-access", sign_billing_jwt(WALLET))
    assert res.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_support_cannot_read_or_change_the_switches() -> None:
    _access()
    for method in ("get", "put"):
        res = _call(method, "/api/auto-publish/support-access", _support_token())
        assert res.status_code == status.HTTP_401_UNAUTHORIZED


# ---- the support token -----------------------------------------------------------


@pytest.mark.django_db
def test_support_token_is_not_a_billing_token() -> None:
    token = _support_token()
    with pytest.raises(jwt.PyJWTError):
        verify_billing_jwt(token)
    actor = verify_support_token(token)
    assert actor.wallet == WALLET
    assert actor.staff_user_id == _STAFF_ID["id"]


@pytest.mark.django_db
def test_support_is_refused_when_access_is_off() -> None:
    _premium()
    _access(enabled=False)
    pipeline = _pipeline()
    res = _call("get", f"/api/auto-publish/pipelines/{pipeline.pk}", _support_token())
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json() == {"error": "support_access_off"}


@pytest.mark.django_db
def test_support_reads_the_owners_pipelines() -> None:
    _premium()
    _access()
    mine = _pipeline()
    _pipeline(wallet_address=OTHER)
    res = _call("get", "/api/auto-publish/pipelines", _support_token())
    assert [p["id"] for p in res.json()["pipelines"]] == [mine.pk]


@pytest.mark.django_db
def test_support_cannot_use_the_owners_other_endpoints() -> None:
    """Grants, Check now and billing stay the owner's (0219)."""
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    token = _support_token()
    for method, path in (
        ("post", "/api/auto-publish/automation/revoke"),
        ("post", "/api/auto-publish/automation/prepare"),
        ("get", "/api/auto-publish/automation"),
        ("post", f"/api/auto-publish/pipelines/{pipeline.pk}/check"),
        ("get", "/api/billing/status"),
    ):
        res = _call(method, path, token, {})
        assert res.status_code == status.HTTP_401_UNAUTHORIZED, path


def _failed_run(pipeline: FeedPipeline, **fields: object) -> FeedItemRun:
    defaults: dict[str, object] = {
        "item_key": "ep14",
        "raw_item": {"title": "Episode 14"},
        "status": FeedItemRun.Status.FAILED,
        "error": "The bundler refused.",
    }
    return FeedItemRun.objects.create(pipeline=pipeline, **{**defaults, **fields})


def _retry_path(pipeline: FeedPipeline, run: FeedItemRun) -> str:
    return f"/api/auto-publish/pipelines/{pipeline.pk}/runs/{run.pk}/retry"


@pytest.mark.django_db
def test_support_tries_a_failed_run_again_with_turn_on_and_a_grant() -> None:
    _premium()
    _access()
    _active_grant()
    pipeline = _pipeline(enabled=True)
    run = _failed_run(pipeline)
    with mock.patch(
        "permapress_api.auto_publish.tasks.map_feed_item.delay",
    ) as map_delay:
        res = _call("post", _retry_path(pipeline, run), _support_token(), {})
    assert res.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.DETECTED
    map_delay.assert_called_once_with(run.pk)
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert change.fields == ["retried"]
    assert change.after == {"runs": [run.pk]}
    assert change.staff_user_id == _STAFF_ID["id"]
    assert change_lines([change]) == ["Tried failed or held items again"]


@pytest.mark.django_db
def test_support_cannot_try_again_without_turn_on() -> None:
    _premium()
    _access(turn_on=False)
    _active_grant()
    pipeline = _pipeline(enabled=True)
    run = _failed_run(pipeline)
    res = _call("post", _retry_path(pipeline, run), _support_token(), {})
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["error"] == "support_publish_off"
    run.refresh_from_db()
    assert run.status == FeedItemRun.Status.FAILED
    assert not FeedPipelineChange.objects.exists()


@pytest.mark.django_db
def test_support_cannot_try_again_without_the_owners_grant() -> None:
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    run = _failed_run(pipeline)
    res = _call("post", _retry_path(pipeline, run), _support_token(), {})
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "grant_inactive"


@pytest.mark.django_db
def test_support_releases_a_held_name_and_it_is_recorded() -> None:
    _premium()
    _access()
    _active_grant()
    pipeline = _pipeline(enabled=True)
    run = _failed_run(
        pipeline,
        status=FeedItemRun.Status.HELD,
        held_author="Ada Example",
        raw_item={"title": "Episode 14", "rss-creator": "Ada Example"},
    )
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay"):
        res = _call(
            "post",
            f"/api/auto-publish/pipelines/{pipeline.pk}/release",
            _support_token(),
            {"heldAuthor": "Ada Example"},
        )
    assert res.status_code == status.HTTP_200_OK
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert change.after == {"runs": [run.pk]}


@pytest.mark.django_db
def test_support_cannot_release_without_turn_on() -> None:
    _premium()
    _access(turn_on=False)
    _active_grant()
    pipeline = _pipeline(enabled=True)
    res = _call(
        "post",
        f"/api/auto-publish/pipelines/{pipeline.pk}/release",
        _support_token(),
        {"heldAuthor": "Ada Example"},
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["error"] == "support_publish_off"


@pytest.mark.django_db
def test_support_cannot_cancel_a_queued_run() -> None:
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    run = _failed_run(pipeline, status=FeedItemRun.Status.AWAITING_SIGNER)
    res = _call(
        "post",
        f"/api/auto-publish/pipelines/{pipeline.pk}/runs/{run.pk}/cancel",
        _support_token(),
        {},
    )
    assert res.status_code == status.HTTP_401_UNAUTHORIZED


# ---- creating --------------------------------------------------------------------


@pytest.mark.django_db
def test_support_creates_a_pipeline_off() -> None:
    _premium()
    _access()
    res = _call(
        "post",
        "/api/auto-publish/pipelines",
        _support_token(),
        {
            "publicationSeedUid": "pub-uid",
            "feedUrl": "https://saltline.example/rss",
            "mappingDocument": MAPPING,
            "enabled": True,
        },
    )
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["enabled"] is False
    pipeline = FeedPipeline.objects.get(pk=res.json()["id"])
    assert pipeline.wallet_address == WALLET
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert (change.actor, change.fields, change.staff_user_id) == (
        "support",
        ["created"],
        _STAFF_ID["id"],
    )


@pytest.mark.django_db
def test_the_owner_sees_when_support_last_changed_a_feed() -> None:
    _premium()
    _access()
    pipeline = _pipeline()
    owner = sign_billing_jwt(WALLET)
    path = f"/api/auto-publish/pipelines/{pipeline.pk}"
    assert _call("get", path, owner).json()["supportChangedAt"] is None
    res = _call(
        "put",
        path,
        _support_token(),
        _body(pipeline, feedUrl="https://saltline.example/feed"),
    )
    assert res.status_code == status.HTTP_200_OK
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert (
        _call("get", path, owner).json()["supportChangedAt"]
        == change.created_at.isoformat()
    )


@pytest.mark.django_db
def test_support_repeating_a_create_changes_nothing() -> None:
    _premium()
    _access()
    body = {
        "publicationSeedUid": "pub-uid",
        "feedUrl": "https://saltline.example/rss",
        "mappingDocument": MAPPING,
        "enabled": True,
        "createKey": "draft-1",
    }
    first = _call("post", "/api/auto-publish/pipelines", _support_token(), body)
    again = _call("post", "/api/auto-publish/pipelines", _support_token(), body)
    assert first.status_code == status.HTTP_201_CREATED
    assert again.status_code == status.HTTP_200_OK
    assert again.json()["id"] == first.json()["id"]
    assert again.json()["enabled"] is False
    assert FeedPipelineChange.objects.count() == 1


@pytest.mark.django_db
def test_support_cannot_create_without_create_auto_publish() -> None:
    _premium()
    _access(create=False)
    res = _call(
        "post",
        "/api/auto-publish/pipelines",
        _support_token(),
        {
            "publicationSeedUid": "pub-uid",
            "feedUrl": "https://saltline.example/rss",
            "mappingDocument": MAPPING,
        },
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json() == {"error": "support_create_off"}


# ---- a feed that is off ----------------------------------------------------------


@pytest.mark.django_db
def test_support_changes_a_feed_that_is_off_and_it_is_recorded() -> None:
    _premium()
    _access()
    pipeline = _pipeline()
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, mappingDocument=CHANGED_MAPPING),
    )
    assert res.status_code == status.HTTP_200_OK
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert change.fields == ["mapping_document"]
    assert change.actor == "support"


@pytest.mark.django_db
def test_owner_writes_are_not_recorded_yet() -> None:
    _premium()
    pipeline = _pipeline()
    _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        sign_billing_jwt(WALLET),
        _body(pipeline, mappingDocument=CHANGED_MAPPING),
    )
    assert not FeedPipelineChange.objects.exists()


@pytest.mark.django_db
def test_support_turns_on_with_turn_on_and_an_active_grant() -> None:
    _premium()
    _access()
    _active_grant()
    pipeline = _pipeline()
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, enabled=True),
    )
    assert res.status_code == status.HTTP_200_OK
    assert res.json()["enabled"] is True
    assert FeedPipelineChange.objects.get(pipeline=pipeline).fields == ["enabled"]


@pytest.mark.django_db
def test_support_cannot_turn_on_without_turn_on() -> None:
    _premium()
    _access(turn_on=False)
    _active_grant()
    pipeline = _pipeline()
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, enabled=True),
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json() == {"error": "support_turn_on_off"}
    pipeline.refresh_from_db()
    assert pipeline.enabled is False


@pytest.mark.django_db
def test_support_cannot_turn_on_without_the_owners_grant() -> None:
    _premium()
    _access()
    pipeline = _pipeline()
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, enabled=True),
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"error": "grant_inactive"}


# ---- a feed that is on (0224) ----------------------------------------------------


@pytest.mark.django_db
def test_support_cannot_change_a_running_feed() -> None:
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, mappingDocument=CHANGED_MAPPING, enabled=True),
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json() == {"error": "support_feed_is_on"}
    pipeline.refresh_from_db()
    assert pipeline.mapping_document == MAPPING
    assert pipeline.enabled is True


@pytest.mark.django_db
def test_support_turning_a_running_feed_off_changes_nothing_else() -> None:
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, mappingDocument=CHANGED_MAPPING, enabled=False),
    )
    assert res.status_code == status.HTTP_200_OK
    pipeline.refresh_from_db()
    assert pipeline.enabled is False
    assert pipeline.mapping_document == MAPPING
    assert FeedPipelineChange.objects.get(pipeline=pipeline).fields == ["enabled"]


def _running_republish(pipeline: FeedPipeline) -> Migration:
    return Migration.objects.create(
        wallet_address=pipeline.wallet_address,
        publication_seed_uid=pipeline.publication_seed_uid,
        pipeline=pipeline,
        source_url="https://saltline.example/",
        scope="https://saltline.example/",
        status=Migration.Status.RUNNING,
    )


@pytest.mark.django_db
def test_support_turning_a_feed_off_ignores_its_publication() -> None:
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    _running_republish(pipeline)
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(pipeline, publicationSeedUid="other-uid", enabled=False),
    )
    assert res.status_code == status.HTTP_200_OK, res.content
    pipeline.refresh_from_db()
    assert pipeline.enabled is False
    assert pipeline.publication_seed_uid == "pub-uid"


@pytest.mark.django_db
def test_support_cannot_change_the_publication_during_a_republish() -> None:
    _premium()
    _access()
    pipeline = _pipeline()
    _running_republish(pipeline)
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        _support_token(),
        _body(
            pipeline,
            publicationSeedUid="other-uid",
            mappingDocument=CHANGED_MAPPING,
        ),
    )
    assert res.status_code == status.HTTP_409_CONFLICT, res.content
    assert res.json()["error"].startswith("A Re-publish is using this feed")
    pipeline.refresh_from_db()
    assert pipeline.publication_seed_uid == "pub-uid"
    assert pipeline.mapping_document == MAPPING
    assert not FeedPipelineChange.objects.filter(pipeline=pipeline).exists()


@pytest.mark.django_db
def test_support_assigns_author_names_on_a_running_feed() -> None:
    """Assigning a name never pauses (0185), so support may do it while on (0224)."""
    _premium()
    _access()
    pipeline = _pipeline(enabled=True)
    res = _call(
        "put",
        f"/api/auto-publish/pipelines/{pipeline.pk}/authors",
        _support_token(),
        {"entries": [{"value": "Mira Chen", "ref": "0xidentity-mira"}]},
    )
    assert res.status_code == status.HTTP_200_OK
    pipeline.refresh_from_db()
    assert pipeline.enabled is True
    assert FeedPipelineChange.objects.get(pipeline=pipeline).fields == [
        "mapping_document",
    ]


@pytest.mark.django_db
def test_a_token_stops_working_when_its_user_loses_staff(staff_id: int) -> None:
    _premium()
    _access()
    pipeline = _pipeline()
    token = _support_token()
    path = f"/api/auto-publish/pipelines/{pipeline.pk}"
    assert _call("get", path, token).status_code == status.HTTP_200_OK
    get_user_model().objects.filter(pk=staff_id).update(is_staff=False)
    assert _call("get", path, token).status_code == status.HTTP_401_UNAUTHORIZED


@pytest.mark.django_db
def test_turning_access_off_refuses_supports_next_request() -> None:
    _premium()
    access = _access()
    pipeline = _pipeline()
    token = _support_token()
    path = f"/api/auto-publish/pipelines/{pipeline.pk}"
    assert _call("get", path, token).status_code == status.HTTP_200_OK
    access.enabled = False
    access.save()
    res = _call("put", path, token, _body(pipeline, mappingDocument=CHANGED_MAPPING))
    assert res.status_code == status.HTTP_403_FORBIDDEN
    pipeline.refresh_from_db()
    assert pipeline.mapping_document == MAPPING


# ---- the staff entry points ------------------------------------------------------


def _staff_client(client):
    client.force_login(UserFactory.create(is_staff=True))
    return client


@pytest.mark.django_db
def test_open_in_app_sends_staff_to_the_app_with_a_token(client, settings) -> None:
    settings.AUTH_DOMAIN = "https://app.permapress.example"
    _access()
    pipeline = _pipeline()
    res = _staff_client(client).get(f"/{settings.ADMIN_URL}support/open/{pipeline.pk}/")
    assert res.status_code == status.HTTP_302_FOUND
    url = urlsplit(res["Location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == (
        f"https://app.permapress.example/auto-publish/{pipeline.pk}"
    )
    assert url.fragment.startswith("support=")
    actor = verify_support_token(url.fragment.removeprefix("support="))
    assert actor.wallet == WALLET


@pytest.mark.django_db
def test_open_in_app_refused_when_access_is_off(client, settings) -> None:
    _access(enabled=False)
    pipeline = _pipeline()
    res = _staff_client(client).get(f"/{settings.ADMIN_URL}support/open/{pipeline.pk}/")
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_new_for_this_wallet_needs_create(client, settings) -> None:
    _access(create=False)
    res = _staff_client(client).get(f"/{settings.ADMIN_URL}support/new/{WALLET}/")
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_entry_points_need_a_staff_session(client, settings) -> None:
    _access()
    pipeline = _pipeline()
    client.force_login(UserFactory.create(is_staff=False))
    res = client.get(f"/{settings.ADMIN_URL}support/open/{pipeline.pk}/")
    assert res.status_code == status.HTTP_302_FOUND
    assert "login" in res["Location"]


@pytest.mark.django_db
def test_no_tokens_without_a_secret(client, settings) -> None:
    settings.SUPPORT_JWT_SECRET = ""
    _access()
    pipeline = _pipeline()
    res = _staff_client(client).get(f"/{settings.ADMIN_URL}support/open/{pipeline.pk}/")
    assert res.status_code == status.HTTP_503_SERVICE_UNAVAILABLE


@pytest.mark.django_db
def test_pipeline_admin_shows_access_and_read_only_map(client, settings) -> None:
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    _access(create=False)
    pipeline = _pipeline()
    res = client.get(
        f"/{settings.ADMIN_URL}auto_publish/feedpipeline/{pipeline.pk}/change/",
    )
    assert res.status_code == status.HTTP_200_OK
    page = res.content.decode()
    assert "Open in app" in page
    assert "New Auto-publish for this wallet" not in page
    assert 'name="mapping_document"' not in page


# ---- support mode's session ------------------------------------------------------


@pytest.mark.django_db
def test_support_session_says_whose_page_and_which_verbs() -> None:
    _premium()
    _access(create=False, turn_on=True)
    res = _call("get", "/api/auto-publish/support/session", _support_token())
    assert res.status_code == status.HTTP_200_OK
    body = res.json()
    assert body["ownerAddress"] == WALLET
    assert (body["canCreate"], body["canTurnOn"]) == (False, True)
    assert (body["premium"], body["grantActive"]) == (True, False)
    assert body["staffName"]
    assert body["attesters"] == [WALLET]


@pytest.mark.django_db
def test_support_session_is_refused_once_access_is_off_and_to_the_owner() -> None:
    _premium()
    _access(enabled=False)
    res = _call("get", "/api/auto-publish/support/session", _support_token())
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json() == {"error": "support_access_off"}
    owner = _call("get", "/api/auto-publish/support/session", sign_billing_jwt(WALLET))
    assert owner.json() == {"error": "support_only"}


@pytest.mark.django_db
def test_the_owner_reports_their_managed_account_for_support_to_read_by() -> None:
    _premium()
    _access()
    managed = "0x00000000000000000000000000000000000000AB"
    res = _call(
        "put",
        "/api/auto-publish/managed-account",
        sign_billing_jwt(WALLET),
        {"managedAddress": managed},
    )
    assert res.status_code == status.HTTP_204_NO_CONTENT
    _active_grant()  # its managed account is another address
    session = _call("get", "/api/auto-publish/support/session", _support_token()).json()
    assert session["attesters"] == [
        WALLET,
        managed.lower(),
        "0x00000000000000000000000000000000000000cc",
    ]


@pytest.mark.django_db
def test_only_the_owner_reports_a_managed_account() -> None:
    _premium()
    _access()
    body = {"managedAddress": "0x00000000000000000000000000000000000000ab"}
    res = _call("put", "/api/auto-publish/managed-account", _support_token(), body)
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    bad = _call(
        "put",
        "/api/auto-publish/managed-account",
        sign_billing_jwt(WALLET),
        {"managedAddress": "nope"},
    )
    assert bad.status_code == status.HTTP_400_BAD_REQUEST


# ---- a superuser changes support access in the admin (0241) -----------------------


def _access_admin_url(settings, access: SupportAccess) -> str:
    return f"/{settings.ADMIN_URL}auto_publish/supportaccess/{access.pk}/change/"


@pytest.mark.django_db
def test_a_superuser_turns_on_support_access_with_a_reason(client, settings) -> None:
    access = _access(enabled=False, create=False, turn_on=False)
    superuser = UserFactory.create(is_staff=True, is_superuser=True)
    client.force_login(superuser)
    res = client.post(
        _access_admin_url(settings, access),
        {
            "enabled": "on",
            "can_turn_on": "on",
            "reason": "Owner asked by email on 28 Oct",
        },
    )
    assert res.status_code == status.HTTP_302_FOUND
    access.refresh_from_db()
    assert (access.enabled, access.can_create, access.can_turn_on) == (
        True,
        False,
        True,
    )
    logged = {
        (c.field, c.value, c.staff_user_id, c.reason)
        for c in SupportAccessChange.objects.filter(wallet_address=WALLET)
    }
    assert logged == {
        ("enabled", True, superuser.pk, "Owner asked by email on 28 Oct"),
        ("can_turn_on", True, superuser.pk, "Owner asked by email on 28 Oct"),
    }


@pytest.mark.django_db
def test_the_admin_needs_a_reason_and_a_superuser(client, settings) -> None:
    access = _access(enabled=False)
    client.force_login(UserFactory.create(is_staff=True, is_superuser=True))
    res = client.post(
        _access_admin_url(settings, access),
        {"enabled": "on", "reason": " "},
    )
    assert res.status_code == status.HTTP_200_OK  # the form again, with the error
    access.refresh_from_db()
    assert access.enabled is False

    client.force_login(UserFactory.create(is_staff=True, is_superuser=False))
    res = client.post(
        _access_admin_url(settings, access),
        {"enabled": "on", "reason": "x"},
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    access.refresh_from_db()
    assert access.enabled is False
    assert not SupportAccessChange.objects.exists()


@pytest.mark.django_db
def test_support_cannot_delete_a_pipeline() -> None:
    """Deleting signs as the owner (0219), so a support token isn't accepted."""
    _premium()
    _access(enabled=True)
    pipeline = _pipeline()
    path = f"/api/auto-publish/pipelines/{pipeline.pk}"
    res = _call("delete", path, _support_token())
    assert res.status_code == status.HTTP_401_UNAUTHORIZED
    assert FeedPipeline.objects.filter(pk=pipeline.pk).exists()


@pytest.mark.django_db
@pytest.mark.parametrize("extra", [{}, {"testId": str(uuid.uuid4())}])
@pytest.mark.parametrize(
    ("enabled", "wallet", "expected"),
    [
        (True, WALLET, status.HTTP_200_OK),
        (False, WALLET, status.HTTP_403_FORBIDDEN),
        (True, OTHER, status.HTTP_403_FORBIDDEN),
    ],
    ids=["on", "off", "another-owner"],
)
def test_support_runs_a_test_with_or_without_a_test_id(
    extra: dict,
    enabled: bool,  # noqa: FBT001
    wallet: str,
    expected: int,
) -> None:
    _premium()
    _premium(OTHER)
    _access(enabled=enabled)
    _access(wallet=OTHER)
    pipeline = _pipeline()
    base = "permapress_api.auto_publish"
    with (
        mock.patch(f"{base}.services.fetch_feed_xml", return_value="<rss/>"),
        mock.patch(f"{base}.feed_test.fetch_feed_xml", return_value="<rss/>"),
        mock.patch(f"{base}.services.parse_feed_xml", return_value=[{"guid": "g"}]),
        mock.patch(f"{base}.views.parse_feed_xml", return_value=[{"guid": "g"}]),
        mock.patch(f"{base}.services.apply_mapping", return_value={}),
    ):
        res = _call(
            "post",
            f"/api/auto-publish/pipelines/{pipeline.pk}/test",
            _support_token(wallet),
            {"itemIndex": 0, **extra},
        )
    assert res.status_code == expected
