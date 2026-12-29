from __future__ import annotations

from datetime import timedelta

import pytest
from django.core.cache import cache
from django.utils import timezone
from rest_framework.test import APIClient

from permapress_api import features
from permapress_api.billing.jwt_utils import sign_billing_jwt
from permapress_api.uploads import allowance
from permapress_api.uploads.models import AllowanceOverride
from permapress_api.uploads.models import PublishPass
from permapress_api.uploads.models import UploadCharge

pytestmark = pytest.mark.django_db

MIB = 1024 * 1024
WALLET = "0x" + "a" * 40
PASSES = "/api/publish/passes"
ALLOWANCE = "/api/publish/allowance"
RESERVE = "/internal/uploads/reserve"
SECRET = "made-up-meter-secret"  # noqa: S105


@pytest.fixture(autouse=True)
def _setup(settings):
    cache.clear()
    settings.UPLOAD_METER_SECRET = SECRET


@pytest.fixture
def flag(monkeypatch):
    def turn(*, on: bool) -> None:
        flags = {**features._flags(), "publish-allowance": {"on": []}}  # noqa: SLF001
        if on:
            flags["publish-allowance"]["on"] = [features.environment()]
        monkeypatch.setattr(features, "_flags", lambda: flags)

    turn(on=True)
    return turn


@pytest.fixture
def owner(flag) -> APIClient:
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {sign_billing_jwt(WALLET)}")
    return client


def post_internal(path: str, body: dict, secret: str | None = SECRET):
    headers = {} if secret is None else {"X-Upload-Meter-Secret": secret}
    return APIClient().post(path, body, format="json", headers=headers)


def reserve(token: str = "", size: int = MIB, ip: str = "203.0.113.7"):
    return post_internal(RESERVE, {"pass": token, "bytes": size, "ip": ip})


def test_a_pass_and_what_is_left(owner):
    res = owner.post(PASSES, {"bytes": MIB}, format="json")
    assert res.status_code == 201  # noqa: PLR2004
    body = res.json()
    assert len(body["pass"]) >= 43  # noqa: PLR2004
    assert body["allowance"] == {
        "usedBytes": 0,
        "limitBytes": 25 * MIB,
        "freesAt": None,
    }
    assert res["Cache-Control"] == "no-store"
    assert not PublishPass.objects.filter(token_hash=body["pass"]).exists()


def test_more_than_is_left_makes_no_pass(owner):
    now = timezone.now()
    made = allowance.reserve(allowance.issue_pass(WALLET, now), 21 * MIB, now)
    assert made.refusal is None
    PublishPass.objects.all().delete()
    res = owner.post(PASSES, {"bytes": 12 * MIB}, format="json")
    assert res.status_code == 403  # noqa: PLR2004
    body = res.json()
    day = now + timedelta(days=30)
    assert body["code"] == "allowance"
    assert body["error"] == (
        "This publish needs 12 MB and you have 4 MB left. "
        f"More frees up on {day.day} {day:%B}. Nothing was uploaded."
    )
    assert body["allowance"]["freesAt"] is not None
    assert not PublishPass.objects.exists()


def test_a_publish_no_window_could_hold_says_the_limit(owner):
    body = owner.post(PASSES, {"bytes": 30 * MIB}, format="json").json()
    assert body["error"] == (
        "This publish needs 30 MB and you have 25 MB left. "
        "One account can publish 25 MB in 30 days. Nothing was uploaded."
    )


def test_a_publish_of_unknown_size_needs_room_for_the_least(owner):
    assert owner.post(PASSES, {}, format="json").status_code == 201  # noqa: PLR2004
    AllowanceOverride.objects.create(wallet=WALLET, limit_bytes=1, reason="a test")
    assert owner.post(PASSES, {}, format="json").status_code == 403  # noqa: PLR2004


def test_the_shared_limit_has_its_own_words(owner, settings):
    settings.UPLOAD_SHARED_DAILY_BYTES = 0
    body = owner.post(PASSES, {"bytes": 1}, format="json").json()
    assert (body["code"], body["error"]) == (
        "shared",
        (
            "Publishing without Premium is full for today. Try again tomorrow. "
            "Nothing was uploaded."
        ),
    )


@pytest.mark.parametrize("size", ["1", -1, 1.5, True, []])
def test_a_size_that_is_not_one_is_400(owner, size):
    assert owner.post(PASSES, {"bytes": size}, format="json").status_code == 400  # noqa: PLR2004


def test_the_61st_pass_in_an_hour_waits(owner):
    codes = [owner.post(PASSES, {}, format="json").status_code for _ in range(61)]
    assert codes == [201] * 60 + [429]


def test_the_allowance(owner):
    now = timezone.now()
    allowance.reserve(allowance.issue_pass(WALLET, now), 2 * MIB, now)
    body = owner.get(ALLOWANCE).json()
    assert (body["usedBytes"], body["limitBytes"]) == (2 * MIB, 25 * MIB)
    assert body["freesAt"] is not None


def test_no_token_is_401_and_the_flag_off_is_404(owner, flag):
    assert APIClient().post(PASSES).status_code == 401  # noqa: PLR2004
    assert APIClient().get(ALLOWANCE).status_code == 401  # noqa: PLR2004
    flag(on=False)
    assert owner.post(PASSES).status_code == 404  # noqa: PLR2004
    assert owner.get(ALLOWANCE).status_code == 404  # noqa: PLR2004


def test_the_capability_follows_the_flag(flag):
    def names() -> list[str]:
        return APIClient().get("/api/version").json()["capabilities"]

    assert "publish-allowance" in names()
    flag(on=False)
    assert "publish-allowance" not in names()


def test_reserve_then_settle(owner):
    token = owner.post(PASSES, {}, format="json").json()["pass"]
    body = reserve(token).json()
    assert body["allow"] is True
    path = f"/internal/uploads/{body['chargeId']}/settle"
    assert post_internal(path, {"stored": False}).status_code == 204  # noqa: PLR2004
    assert UploadCharge.objects.get().state == UploadCharge.State.REFUSED


def test_each_refusal_has_a_status(owner, settings):
    token = owner.post(PASSES, {}, format="json").json()["pass"]
    assert reserve().json() == {"allow": False, "status": 401}
    assert reserve("made up").json() == {"allow": False, "status": 401}
    assert reserve(token, 26 * MIB).json() == {"allow": False, "status": 402}
    settings.UPLOAD_SHARED_DAILY_BYTES = 0
    assert reserve(token).json() == {"allow": False, "status": 429}


def test_with_the_flag_off_nothing_is_charged(owner, flag):
    token = owner.post(PASSES, {}, format="json").json()["pass"]
    flag(on=False)
    assert reserve().json() == {"allow": True, "chargeId": None}
    assert reserve(token).json() == {"allow": True, "chargeId": None}
    assert not UploadCharge.objects.exists()


@pytest.mark.parametrize("on", [True, False])
def test_the_61st_upload_in_an_hour_from_one_address(flag, on):
    flag(on=on)
    first = [reserve(ip="203.0.113.7").json().get("status") for _ in range(60)]
    assert 429 not in first  # noqa: PLR2004
    assert reserve(ip="203.0.113.7").json() == {"allow": False, "status": 429}
    assert reserve(ip="203.0.113.8").json().get("status") != 429  # noqa: PLR2004


def test_a_reserve_without_a_size_is_400(flag):
    assert post_internal(RESERVE, {"pass": "x"}).status_code == 400  # noqa: PLR2004


@pytest.mark.parametrize("secret", [None, "", "wrong"])
def test_the_internal_routes_need_the_secret(secret):
    settle = "/internal/uploads/00000000-0000-0000-0000-000000000000/settle"
    for path in (RESERVE, settle):
        res = post_internal(path, {"bytes": 1, "stored": True}, secret)
        assert res.status_code == 404  # noqa: PLR2004


@pytest.mark.parametrize("secret", [None, ""])
def test_an_unset_secret_opens_nothing(settings, secret):
    settings.UPLOAD_METER_SECRET = ""
    assert post_internal(RESERVE, {"bytes": 1}, secret).status_code == 404  # noqa: PLR2004
