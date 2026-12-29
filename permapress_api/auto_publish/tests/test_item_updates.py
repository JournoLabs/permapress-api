"""An item that changes in the feed publishes an update once it settles (0269)."""

from __future__ import annotations

from datetime import timedelta
from unittest import mock

import pytest
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from permapress_api.auto_publish import tasks
from permapress_api.auto_publish.item_updates import FEED_OFF
from permapress_api.auto_publish.item_updates import MANY_CHANGES
from permapress_api.auto_publish.item_updates import NOTHING_SENT
from permapress_api.auto_publish.item_updates import TOO_OLD
from permapress_api.auto_publish.item_updates import UNPUBLISHED
from permapress_api.auto_publish.item_updates import UpdateActionRefusedError
from permapress_api.auto_publish.item_updates import item_source
from permapress_api.auto_publish.item_updates import normalize_value
from permapress_api.auto_publish.item_updates import patch_for
from permapress_api.auto_publish.item_updates import publish_held_update
from permapress_api.auto_publish.item_updates import publish_update
from permapress_api.auto_publish.item_updates import settle_stranded_update
from permapress_api.auto_publish.item_updates import settle_updates
from permapress_api.auto_publish.item_updates import sweep_updates
from permapress_api.auto_publish.item_updates import update_in_flight
from permapress_api.auto_publish.item_updates import update_preview
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SupportAccess
from permapress_api.auto_publish.publish_client import UpdateRefusedError
from permapress_api.auto_publish.services import _record_seal
from permapress_api.auto_publish.services import poll_pipeline
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.billing.models import Subscription
from permapress_api.users.tests.factories import UserFactory

WALLET = "0x00000000000000000000000000000000000000a1"
MANAGED = "0x00000000000000000000000000000000000000cc"
SEED = "0x" + "5e" * 32
HEAD = {"title": "0x" + "01" * 32, "html": "0x" + "02" * 32}
MAPPING = {
    "version": 1,
    "sourceKind": "rss",
    "mappings": [
        {"sourceId": "rss-title", "propertyName": "title"},
        {
            "propertyName": "slug",
            "resolve": "derive",
            "derive": {"from": "title", "fallback": True},
        },
        {"sourceId": "rss-content:encoded", "propertyName": "html"},
        {"sourceId": "rss-enclosure-0", "propertyName": "featureImage"},
    ],
}
BODY = "<p>" + "The council voted to close the library on Fridays. " * 4 + "</p>"


def _item(
    n: int = 1,
    *,
    title: str = "Library hours",
    body: str = BODY,
    **extra,
) -> dict:
    return {"guid": f"urn:item:{n}", "title": title, "content:encoded": body, **extra}


def _bag(item: dict) -> dict:
    return {
        "title": item["title"],
        "slug": item["title"].lower().replace(" ", "-"),
        "html": item["content:encoded"],
        "publication": "pub-uid",
    }


@pytest.fixture(autouse=True)
def _chain(settings) -> None:
    settings.CHAIN_ID = 11155420
    settings.FEED_UPDATE_SETTLE_SECONDS = 1800
    settings.PERMAPRESS_ENV = "staging"


@pytest.fixture
def premium(db) -> str:
    Subscription.objects.create(
        wallet_address=WALLET,
        stripe_customer_id="cus_upd",
        stripe_subscription_id="sub_upd",
        status="active",
        current_period_end=1_800_000_000,
        cancel_at_period_end=False,
        updated_at=1,
    )
    return WALLET


@pytest.fixture
def grant(db) -> PublishAutomationGrant:
    return PublishAutomationGrant.objects.create(
        wallet_address=WALLET,
        managed_address=MANAGED,
        session_key_address="0x00000000000000000000000000000000000000dd",
        session_key_private_key_encrypted="x",
        authorization_uid="0x" + "e" * 64,
        status=PublishAutomationGrant.Status.ACTIVE,
        expires_at=timezone.now() + timedelta(days=30),
    )


@pytest.fixture(autouse=True)
def compose():
    """The saved map applied to the item, without the ingest sidecar."""
    with mock.patch(
        "permapress_api.auto_publish.item_updates.compose_property_bag",
        side_effect=lambda _pipeline, raw, *, migration=None: _bag(raw),
    ) as composed:
        yield composed


@pytest.fixture(autouse=True)
def publish_delay():
    with mock.patch(
        "permapress_api.auto_publish.tasks.publish_feed_item_update.delay",
    ) as delay:
        yield delay


@pytest.fixture(autouse=True)
def committed():
    """The test's transaction never commits: send what waits for it at once."""
    with mock.patch(
        "permapress_api.auto_publish.item_updates.send_to_publish",
        side_effect=lambda pk: tasks.publish_feed_item_update.delay(pk),  # noqa: PLW0108
    ):
        yield


@pytest.fixture(autouse=True)
def map_delay():
    with mock.patch("permapress_api.auto_publish.tasks.map_feed_item.delay") as delay:
        yield delay


def _pipeline(**fields) -> FeedPipeline:
    return FeedPipeline.objects.create(
        **{
            "publication_seed_uid": "pub-uid",
            "wallet_address": WALLET,
            "feed_url": "https://saltline.example/rss",
            "mapping_document": MAPPING,
            "enabled": True,
            **fields,
        },
    )


def _sealed(
    pipeline: FeedPipeline,
    item: dict,
    *,
    head: dict | None = HEAD,
) -> FeedItemRun:
    return FeedItemRun.objects.create(
        pipeline=pipeline,
        item_key=item["guid"],
        item_title=item["title"],
        raw_item=item,
        property_bag=_bag(item),
        status=FeedItemRun.Status.SEALED,
        seed_uid=SEED,
        source_item=item,
        head=head,
    )


def _poll(pipeline: FeedPipeline, items: list[dict], *, at=None) -> None:
    with (
        mock.patch(
            "permapress_api.auto_publish.services.fetch_feed_xml",
            return_value="<rss/>",
        ),
        mock.patch(
            "permapress_api.auto_publish.services.parse_feed_xml",
            return_value=items,
        ),
        mock.patch(
            "permapress_api.auto_publish.services.wallet_is_premium",
            return_value=True,
        ),
        mock.patch(
            "django.utils.timezone.now",
            return_value=at or timezone.now(),
        ),
    ):
        poll_pipeline(pipeline)


# ---- what counts as a change -----------------------------------------------------


def test_markup_whitespace_and_media_queries_are_not_changes() -> None:
    assert normalize_value("<p>Hello   <b>world</b></p>") == normalize_value(
        "<div>Hello world</div>",
    )
    assert normalize_value("https://cdn.example/a.jpg?sig=1&utm=x") == normalize_value(
        "https://cdn.example/a.jpg?sig=2",
    )
    assert normalize_value('<p>x<img src="https://cdn.example/a.jpg?s=1"></p>') == (
        normalize_value('<p>x <img src="https://cdn.example/a.jpg?s=2"></p>')
    )


def test_one_word_is_a_change() -> None:
    assert normalize_value("<p>The plan is legal.</p>") != normalize_value(
        "<p>The plan is not legal.</p>",
    )


def test_the_source_is_the_fields_the_map_reads() -> None:
    item = _item(
        enclosure={"$": {"url": "https://cdn.example/a.jpg?x=1"}},
        author="Ignored",
    )
    source = item_source(MAPPING, item)
    assert set(source) == {"title", "html", "featureImage"}
    assert source["featureImage"] == "https://cdn.example/a.jpg"


def test_a_map_that_extracts_the_page_reads_the_updated_date() -> None:
    mapping = {
        **MAPPING,
        "mappings": [
            {"sourceId": "rss-link", "propertyName": "html", "resolve": "extract"},
        ],
    }
    before = item_source(
        mapping,
        {"link": "https://x.example/a", "updated": "2026-11-01"},
    )
    after = item_source(
        mapping,
        {"link": "https://x.example/a", "updated": "2026-11-02"},
    )
    assert before != after


def test_an_update_never_moves_the_slug_or_clears_a_field() -> None:
    previous = {"title": "Old", "slug": "old", "summary": "Dek", "html": "<p>a</p>"}
    bag = {
        "title": "New",
        "slug": "new",
        "summary": "",
        "html": "<p>a</p>",
        "publication": "p",
    }
    assert patch_for(previous, bag) == {"title": "New"}


# ---- poll and settle ----------------------------------------------------------


@pytest.mark.django_db
def test_an_unchanged_item_opens_nothing() -> None:
    pipeline = _pipeline()
    item = _item()
    _sealed(pipeline, item)
    _poll(pipeline, [item])
    assert not FeedItemUpdate.objects.exists()


@pytest.mark.django_db
def test_a_change_publishes_once_it_has_settled_for_30_minutes(publish_delay) -> None:
    pipeline = _pipeline()
    item = _item()
    run = _sealed(pipeline, item)
    t0 = timezone.now()
    fixed = _item(title="Library hours change")
    _poll(pipeline, [fixed], at=t0)
    update = FeedItemUpdate.objects.get()
    assert update.status == FeedItemUpdate.Status.SETTLING
    assert update.changed_fields == ["title"]

    _poll(pipeline, [fixed], at=t0 + timedelta(minutes=29))
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.SETTLING

    _poll(pipeline, [fixed], at=t0 + timedelta(minutes=30))
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.AWAITING_SIGNER
    assert update.patch == {"title": "Library hours change"}
    publish_delay.assert_called_once_with(update.pk)
    assert run.updates.count() == 1


@pytest.mark.django_db
def test_a_burst_of_edits_is_one_update_with_the_newest_text() -> None:
    pipeline = _pipeline()
    _sealed(pipeline, _item())
    t0 = timezone.now()
    _poll(pipeline, [_item(title="Edit 1")], at=t0)
    _poll(pipeline, [_item(title="Edit 2")], at=t0 + timedelta(minutes=20))
    # 40 minutes after the first edit, but only 20 after the last: still settling.
    _poll(pipeline, [_item(title="Edit 2")], at=t0 + timedelta(minutes=40))
    update = FeedItemUpdate.objects.get()
    assert update.status == FeedItemUpdate.Status.SETTLING
    _poll(pipeline, [_item(title="Edit 2")], at=t0 + timedelta(minutes=50))
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.AWAITING_SIGNER
    assert update.patch == {"title": "Edit 2"}


@pytest.mark.django_db
def test_a_feed_that_goes_back_closes_the_change() -> None:
    pipeline = _pipeline()
    item = _item()
    _sealed(pipeline, item)
    _poll(pipeline, [_item(title="Oops")])
    _poll(pipeline, [item])
    update = FeedItemUpdate.objects.get()
    assert update.status == FeedItemUpdate.Status.SKIPPED


@pytest.mark.django_db
def test_leave_it_never_reads_changes() -> None:
    pipeline = _pipeline(on_item_change="leave")
    _sealed(pipeline, _item())
    _poll(pipeline, [_item(title="Changed")])
    assert not FeedItemUpdate.objects.exists()


@pytest.mark.django_db
def test_ask_me_waits_in_needs_you(publish_delay) -> None:
    pipeline = _pipeline(on_item_change="ask")
    _sealed(pipeline, _item())
    t0 = timezone.now()
    _poll(pipeline, [_item(title="Changed")], at=t0)
    _poll(pipeline, [_item(title="Changed")], at=t0 + timedelta(minutes=31))
    update = FeedItemUpdate.objects.get()
    assert (update.status, update.hold_reason) == ("held", "ask")
    publish_delay.assert_not_called()


@pytest.mark.django_db
def test_a_body_that_shrinks_by_more_than_half_waits_whatever_the_setting(
    publish_delay,
) -> None:
    pipeline = _pipeline()
    _sealed(pipeline, _item())
    t0 = timezone.now()
    excerpt = _item(body="<p>The council voted to close the library…</p>")
    _poll(pipeline, [excerpt], at=t0)
    _poll(pipeline, [excerpt], at=t0 + timedelta(minutes=31))
    update = FeedItemUpdate.objects.get()
    assert (update.status, update.hold_reason) == ("held", "shrank")
    publish_delay.assert_not_called()


@pytest.mark.django_db
def test_more_than_five_changes_in_one_poll_hold_all_of_them(publish_delay) -> None:
    pipeline = _pipeline()
    items = [_item(n) for n in range(1, MANY_CHANGES + 2)]
    for item in items:
        _sealed(pipeline, item)
    t0 = timezone.now()
    migrated = [_item(n, title=f"Redesigned {n}") for n in range(1, MANY_CHANGES + 2)]
    new_item = _item(99, title="Brand new")
    _poll(pipeline, [*migrated, new_item], at=t0)
    held = FeedItemUpdate.objects.filter(status="held", hold_reason="many")
    assert held.count() == MANY_CHANGES + 1
    assert len({u.many_at for u in held}) == 1
    # New items keep publishing.
    assert FeedItemRun.objects.filter(item_key="urn:item:99").exists()
    _poll(pipeline, [*migrated, new_item], at=t0 + timedelta(minutes=31))
    publish_delay.assert_not_called()


@pytest.mark.django_db
def test_five_changes_in_one_poll_settle_normally() -> None:
    pipeline = _pipeline()
    for n in range(1, MANY_CHANGES + 1):
        _sealed(pipeline, _item(n))
    _poll(pipeline, [_item(n, title=f"Fixed {n}") for n in range(1, MANY_CHANGES + 1)])
    settling = FeedItemUpdate.objects.filter(status="settling")
    assert settling.count() == MANY_CHANGES


@pytest.mark.django_db
def test_a_run_published_before_heads_were_recorded_waits_for_the_owner() -> None:
    pipeline = _pipeline()
    _sealed(pipeline, _item(), head=None)
    t0 = timezone.now()
    _poll(pipeline, [_item(title="Changed")], at=t0)
    _poll(pipeline, [_item(title="Changed")], at=t0 + timedelta(minutes=31))
    update = FeedItemUpdate.objects.get()
    assert (update.status, update.hold_reason) == ("held", "head_unknown")


@pytest.mark.django_db
def test_a_run_sealed_before_0269_compares_with_what_it_first_read() -> None:
    pipeline = _pipeline()
    item = _item()
    run = _sealed(pipeline, item)
    run.source_item = None
    run.save(update_fields=["source_item"])
    _poll(pipeline, [item])
    assert not FeedItemUpdate.objects.exists()
    _poll(pipeline, [_item(title="Changed")])
    assert FeedItemUpdate.objects.get().changed_fields == ["title"]


@pytest.mark.django_db
def test_a_map_change_alone_republishes_nothing() -> None:
    pipeline = _pipeline()
    item = _item(description="A dek")
    _sealed(pipeline, item)
    pipeline.mapping_document = {
        **MAPPING,
        "mappings": [
            *MAPPING["mappings"],
            {"sourceId": "rss-description", "propertyName": "summary"},
        ],
    }
    pipeline.save()
    _poll(pipeline, [item])
    assert not FeedItemUpdate.objects.exists()
    # Once the item changes, the update carries the new field too.
    _poll(pipeline, [_item(description="A dek", title="Changed")])
    assert FeedItemUpdate.objects.get().changed_fields == ["title"]


# ---- publish ------------------------------------------------------------------


def _queued(pipeline: FeedPipeline) -> FeedItemUpdate:
    run = _sealed(pipeline, _item())
    return FeedItemUpdate.objects.create(
        run=run,
        status=FeedItemUpdate.Status.AWAITING_SIGNER,
        raw_item=_item(title="Fixed"),
        changed_fields=["title"],
        property_bag=_bag(_item(title="Fixed")),
        patch={"title": "Fixed"},
    )


@pytest.mark.django_db
def test_a_sealed_update_moves_the_run_on(premium, grant) -> None:
    update = _queued(_pipeline())
    new_head = {**HEAD, "title": "0x" + "03" * 32}
    with (
        mock.patch(
            "permapress_api.auto_publish.item_updates.session_key_for_publish",
            return_value={"sessionKeyPrivateKey": "0xk"},
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.read_block",
            return_value=7,
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.publish_update_bag",
            return_value={"outcome": "sealed", "seedUid": SEED, "head": new_head},
        ) as sent,
    ):
        publish_update(update.pk)
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.SEALED
    kwargs = sent.call_args.kwargs
    assert kwargs["seed_uid"] == SEED
    assert kwargs["patch"] == {"title": "Fixed"}
    assert kwargs["expect_head"] == HEAD
    assert kwargs["nonce_key"] == f"update:{update.pk}:1"
    run = update.run
    run.refresh_from_db()
    assert run.head == new_head
    assert run.source_item == update.raw_item
    assert run.property_bag["title"] == "Fixed"


@pytest.mark.django_db
def test_a_post_edited_in_permapress_waits_for_the_owner(premium, grant) -> None:
    update = _queued(_pipeline())
    with (
        mock.patch(
            "permapress_api.auto_publish.item_updates.session_key_for_publish",
            return_value={"sessionKeyPrivateKey": "0xk"},
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.read_block",
            return_value=7,
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.publish_update_bag",
            side_effect=UpdateRefusedError("HEAD_CHANGED", "changed"),
        ),
    ):
        publish_update(update.pk)
    update.refresh_from_db()
    assert (update.status, update.hold_reason) == ("held", "owner_edited")


@pytest.mark.django_db
def test_an_unpublished_post_is_never_updated(premium, grant) -> None:
    update = _queued(_pipeline())
    with (
        mock.patch(
            "permapress_api.auto_publish.item_updates.session_key_for_publish",
            return_value={"sessionKeyPrivateKey": "0xk"},
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.read_block",
            return_value=7,
        ),
        mock.patch(
            "permapress_api.auto_publish.item_updates.publish_update_bag",
            side_effect=UpdateRefusedError("UNPUBLISHED", "unpublished"),
        ),
    ):
        publish_update(update.pk)
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.SKIPPED
    assert "unpublished" in update.error


# ---- tries, claims and what a dead worker left ---------------------------------

MODULE = "permapress_api.auto_publish.item_updates"
LONG_AGO = timedelta(hours=2)


@pytest.fixture
def chain():
    """feed-publish as the worker sees it: `.send` is /update, `.lookup` /lookup."""
    with (
        mock.patch(f"{MODULE}.session_key_for_publish", return_value={}),
        mock.patch(f"{MODULE}.read_block", return_value=7),
        mock.patch(f"{MODULE}.publish_update_bag") as send,
        mock.patch(f"{MODULE}.lookup_nonce_key") as lookup,
    ):
        yield mock.Mock(send=send, lookup=lookup)


@pytest.mark.django_db
def test_a_kms_grant_sends_its_key_reference(premium, grant, chain) -> None:
    key = {"sessionKey": {"keyId": "k", "address": "0xdd"}}
    chain.send.return_value = {"outcome": "sealed", "seedUid": SEED}
    update = _queued(_pipeline())
    with mock.patch(f"{MODULE}.session_key_for_publish", return_value=key):
        publish_update(update.pk)
    assert chain.send.call_args.kwargs["session_key"] == key


@pytest.mark.django_db
def test_a_failed_update_is_not_opened_again_until_the_item_changes(
    premium,
    grant,
    chain,
) -> None:
    pipeline = _pipeline()
    update = _queued(pipeline)
    chain.send.side_effect = RuntimeError("timed out")
    publish_update(update.pk)
    update.refresh_from_db()
    assert update.status == "failed"
    _poll(pipeline, [_item(title="Fixed")])
    assert FeedItemUpdate.objects.count() == 1
    _poll(pipeline, [_item(title="Fixed twice")])
    assert FeedItemUpdate.objects.filter(status="settling").count() == 1
    # The older text can no longer be sent over it.
    with pytest.raises(UpdateActionRefusedError):
        publish_held_update(update, by_owner=True)


@pytest.mark.django_db
def test_an_unpublished_post_opens_nothing_until_the_item_changes() -> None:
    pipeline = _pipeline()
    update = _queued(pipeline)
    FeedItemUpdate.objects.update(status="skipped", error=UNPUBLISHED)
    _poll(pipeline, [update.raw_item])
    assert FeedItemUpdate.objects.count() == 1


@pytest.mark.django_db
def test_try_again_sends_the_same_patch_under_the_same_key(
    premium,
    grant,
    chain,
    compose,
    publish_delay,
) -> None:
    update = _queued(_pipeline())
    chain.send.side_effect = RuntimeError("timed out")
    publish_update(update.pk)
    update.refresh_from_db()
    key = update.nonce_key
    publish_held_update(update, by_owner=True)
    compose.assert_not_called()
    publish_delay.assert_called_once_with(update.pk)
    # The first try had landed after all: nothing is sent again.
    chain.send.reset_mock()
    chain.lookup.return_value = {"outcome": "sealed", "seedUid": SEED}
    publish_update(update.pk)
    chain.send.assert_not_called()
    assert chain.lookup.call_args.kwargs["nonce_key"] == key
    assert chain.lookup.call_args.kwargs["kind"] == "update"
    update.refresh_from_db()
    assert update.status == "sealed"


@pytest.mark.django_db
def test_a_change_mapped_again_after_a_try_goes_out_under_a_new_key(
    premium,
    grant,
    chain,
) -> None:
    update = _queued(_pipeline())
    chain.send.side_effect = UpdateRefusedError("HEAD_CHANGED", "changed")
    publish_update(update.pk)
    update.refresh_from_db()
    assert update.nonce_from_block == 7  # noqa: PLR2004
    publish_held_update(update, by_owner=True)
    assert update.nonce_key == f"update:{update.pk}:2"
    assert update.nonce_from_block is None


@pytest.mark.django_db
def test_an_update_that_landed_in_part_sends_the_rest(premium, grant, chain) -> None:
    update = _queued(_pipeline())
    FeedItemUpdate.objects.update(nonce_from_block=7, nonce_sender=MANAGED)
    chain.lookup.return_value = {"outcome": "partial"}
    chain.send.return_value = {"outcome": "sealed", "seedUid": SEED, "head": HEAD}
    publish_update(update.pk)
    assert chain.send.call_args.kwargs["nonce_key"] == f"update:{update.pk}:1"
    update.refresh_from_db()
    assert update.status == "sealed"


@pytest.mark.django_db
def test_a_reverted_update_goes_out_once_more_under_the_next_key(
    premium,
    grant,
    chain,
) -> None:
    update = _queued(_pipeline())
    chain.send.side_effect = [
        {"outcome": "reverted"},
        {"outcome": "sealed", "seedUid": SEED, "head": HEAD},
    ]
    publish_update(update.pk)
    keys = [c.kwargs["nonce_key"] for c in chain.send.call_args_list]
    assert keys == [f"update:{update.pk}:1", f"update:{update.pk}:2"]


@pytest.mark.django_db
def test_a_worker_that_lost_its_claim_sends_nothing(premium, grant, chain) -> None:
    update = _queued(_pipeline())

    def taken() -> int:
        FeedItemUpdate.objects.update(publishing_at=timezone.now())
        return 7

    with mock.patch(f"{MODULE}.read_block", side_effect=taken):
        publish_update(update.pk)
    chain.send.assert_not_called()


@pytest.mark.django_db
def test_the_sweep_asks_the_chain_and_takes_out_what_may_not_go_on() -> None:
    now = timezone.now()
    pipeline = _pipeline()
    items = [_item(n) for n in range(4)]
    waiting, asked, old, fresh = (
        FeedItemUpdate.objects.create(run=_sealed(pipeline, i), patch={"title": "x"})
        for i in items
    )
    rows = FeedItemUpdate.objects
    rows.filter(pk=waiting.pk).update(
        status="awaiting_signer",
        queued_at=now - LONG_AGO,
    )
    rows.filter(pk=asked.pk).update(status="publishing", publishing_at=now - LONG_AGO)
    rows.filter(pk=old.pk).update(
        status="awaiting_signer",
        queued_at=now - timedelta(hours=25),
    )
    rows.filter(pk=fresh.pk).update(status="publishing", publishing_at=now)
    with mock.patch(
        "permapress_api.auto_publish.tasks.settle_publishing_update.apply_async",
    ) as ask:
        assert sweep_updates(now) == {
            "queued_again": 0,
            "failed": 1,
            "asked": 1,
        }
        assert ask.call_args.kwargs["args"] == [asked.pk]
        old.refresh_from_db()
        assert (old.status, old.error) == ("failed", TOO_OLD)
        waiting.refresh_from_db()
        assert waiting.status == "awaiting_signer"
        FeedPipeline.objects.update(enabled=False)
        sweep_updates(now)
    waiting.refresh_from_db()
    assert (waiting.status, waiting.error) == ("failed", FEED_OFF)


@pytest.mark.django_db
def test_a_stranded_update_settles_by_what_landed(chain) -> None:
    update = _queued(_pipeline())
    rows = FeedItemUpdate.objects.filter(pk=update.pk)
    stranded = {"status": "publishing", "publishing_at": timezone.now() - LONG_AGO}

    rows.update(**stranded)
    settle_stranded_update(update.pk)
    update.refresh_from_db()
    assert (update.status, update.error) == ("failed", NOTHING_SENT)

    rows.update(**stranded, nonce_from_block=7, nonce_sender=MANAGED)
    chain.lookup.return_value = {"outcome": "none"}
    settle_stranded_update(update.pk)
    update.refresh_from_db()
    assert update.status == "failed"
    assert update.nonce_from_block == 7  # noqa: PLR2004

    rows.update(**stranded)
    chain.lookup.return_value = {"outcome": "sealed", "seedUid": SEED}
    settle_stranded_update(update.pk)
    update.refresh_from_db()
    assert update.status == "sealed"
    chain.send.assert_not_called()


@pytest.mark.django_db
def test_an_update_on_its_way_holds_up_delete_until_its_time_is_up() -> None:
    pipeline = _pipeline()
    _queued(pipeline)
    FeedItemUpdate.objects.update(queued_at=timezone.now())
    assert update_in_flight(pipeline)
    FeedItemUpdate.objects.update(queued_at=timezone.now() - LONG_AGO)
    assert not update_in_flight(pipeline)


@pytest.mark.django_db
def test_a_poll_never_writes_over_what_the_owner_just_did() -> None:
    pipeline = _pipeline()
    update = _held(pipeline, "ask")
    stale = FeedItemUpdate.objects.select_related("run__pipeline").get(pk=update.pk)
    FeedItemUpdate.objects.update(status="left")
    with pytest.raises(UpdateActionRefusedError):
        publish_held_update(stale, by_owner=True)
    update.refresh_from_db()
    assert update.status == "left"


# ---- Re-publish -----------------------------------------------------------------


@pytest.mark.django_db
def test_a_republished_post_is_read_against_the_feeds_first_showing(compose) -> None:
    pipeline = _pipeline()
    migration = Migration.objects.create(
        pipeline=pipeline,
        wallet_address=WALLET,
        publication_seed_uid="pub-uid",
        source_url="https://saltline.example/",
        scope="https://saltline.example/",
    )
    # Read from the page, so the feed's version of it differs.
    run = _sealed(pipeline, _item(body="<p>The page has its own markup and text.</p>"))
    FeedItemRun.objects.filter(pk=run.pk).update(
        migration=migration,
        status="publishing",
        source_item=None,
    )
    run.refresh_from_db()
    with mock.patch("permapress_api.auto_publish.services._stamp_republish_seal"):
        _record_seal(run, {"outcome": "sealed", "seedUid": SEED, "head": HEAD})
    run.refresh_from_db()
    assert run.source_item is None
    assert run.head == HEAD

    t0 = timezone.now()
    _poll(pipeline, [_item()], at=t0)
    assert not FeedItemUpdate.objects.exists()
    _poll(pipeline, [_item(title="Changed")], at=t0)
    _poll(pipeline, [_item(title="Changed")], at=t0 + timedelta(minutes=31))
    update = FeedItemUpdate.objects.get()
    assert update.changed_fields == ["title"]
    assert compose.call_args.kwargs["migration"] == migration


# ---- API ----------------------------------------------------------------------


def _owner(client: APIClient):
    return mock.patch(
        "permapress_api.billing.auth.verify_billing_jwt",
        return_value=WALLET,
    )


def _held(
    pipeline: FeedPipeline,
    reason: str,
    *,
    head: dict | None = HEAD,
) -> FeedItemUpdate:
    run = _sealed(pipeline, _item(), head=head)
    fixed = _item(title="Fixed")
    return FeedItemUpdate.objects.create(
        run=run,
        status=FeedItemUpdate.Status.HELD,
        hold_reason=reason,
        raw_item=fixed,
        changed_fields=["title"],
        changed_at=timezone.now() - timedelta(hours=1),
    )


def _support_token(db_user_id: int) -> str:
    return sign_support_token(wallet=WALLET, staff_user_id=db_user_id)


@pytest.mark.django_db
def test_new_pipelines_publish_updates_by_default(premium) -> None:
    client = APIClient()
    with (
        _owner(client),
        mock.patch("permapress_api.auto_publish.views.feed_items", return_value=[]),
    ):
        res = client.post(
            "/api/auto-publish/pipelines",
            {
                "publicationSeedUid": "pub-uid",
                "feedUrl": "https://saltline.example/rss",
                "mappingDocument": MAPPING,
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["onItemChange"] == "publish"


@pytest.mark.django_db
def test_where_updates_are_dark_a_changed_item_is_ignored(
    premium,
    settings,
    publish_delay,
) -> None:
    settings.PERMAPRESS_ENV = "production"
    pipeline = _pipeline(on_item_change="publish")
    _sealed(pipeline, _item(2))
    t0 = timezone.now()
    for minutes in (0, 31):
        _poll(pipeline, [_item(2, title="New")], at=t0 + timedelta(minutes=minutes))
    assert not FeedItemUpdate.objects.exists()
    publish_delay.assert_not_called()
    assert update_preview(pipeline, _item(2, title="New")) is None

    base = f"/api/auto-publish/pipelines/{pipeline.pk}/updates"
    held = _held(pipeline, "ask")
    client = APIClient()
    with _owner(client):
        for method, path in (
            (client.get, base),
            (client.post, f"{base}/{held.pk}/publish"),
            (client.post, f"{base}/{held.pk}/leave"),
        ):
            res = method(path, HTTP_AUTHORIZATION="Bearer x")
            assert res.status_code == status.HTTP_404_NOT_FOUND


@pytest.mark.django_db
def test_a_feed_made_while_updates_are_dark_asks_once_they_ship(
    premium,
    settings,
) -> None:
    """Its owner was never offered the choice, so shipping publishes nothing."""
    settings.PERMAPRESS_ENV = "production"
    client = APIClient()
    with (
        _owner(client),
        mock.patch("permapress_api.auto_publish.views.feed_items", return_value=[]),
    ):
        res = client.post(
            "/api/auto-publish/pipelines",
            {
                "publicationSeedUid": "pub-uid",
                "feedUrl": "https://saltline.example/rss",
                "mappingDocument": MAPPING,
                "onItemChange": "publish",
            },
            format="json",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.status_code == status.HTTP_201_CREATED
    assert res.json()["onItemChange"] == "ask"


@pytest.mark.django_db
def test_turn_on_records_each_published_items_baseline(premium) -> None:
    pipeline = _pipeline(enabled=False)
    item = _item()
    run = _sealed(pipeline, item)
    stale = FeedItemUpdate.objects.create(run=run, status="held", hold_reason="ask")
    edited_while_off = _item(title="Edited while off")
    client = APIClient()
    with (
        _owner(client),
        mock.patch(
            "permapress_api.auto_publish.views.feed_items",
            return_value=[edited_while_off],
        ),
        mock.patch(
            "permapress_api.auto_publish.views._link_or_refuse",
            return_value=None,
        ),
    ):
        res = client.put(
            f"/api/auto-publish/pipelines/{pipeline.pk}",
            {"feedUrl": pipeline.feed_url, "mappingDocument": MAPPING, "enabled": True},
            format="json",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.status_code == status.HTTP_200_OK
    run.refresh_from_db()
    assert run.source_item == edited_while_off
    stale.refresh_from_db()
    assert stale.status == FeedItemUpdate.Status.SKIPPED
    # The change made while off is missed; the next poll sees nothing new.
    pipeline.refresh_from_db()
    _poll(pipeline, [edited_while_off])
    assert not FeedItemUpdate.objects.exclude(pk=stale.pk).exists()


@pytest.mark.django_db
def test_owner_publishes_a_held_change(premium, publish_delay) -> None:
    pipeline = _pipeline()
    update = _held(pipeline, "shrank")
    client = APIClient()
    with _owner(client):
        res = client.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/publish",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.status_code == status.HTTP_200_OK, res.json()
    assert res.json()["update"]["status"] == "awaiting_signer"
    publish_delay.assert_called_once_with(update.pk)


@pytest.mark.django_db
def test_owner_releases_a_hold_over_their_own_edit(premium) -> None:
    pipeline = _pipeline()
    update = _held(pipeline, "owner_edited")
    client = APIClient()
    with _owner(client):
        res = client.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/publish",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.status_code == status.HTTP_200_OK
    update.refresh_from_db()
    assert update.override_head is True
    assert update.status == FeedItemUpdate.Status.AWAITING_SIGNER


@pytest.mark.django_db
def test_leave_it_keeps_the_post_until_the_item_changes_again(premium) -> None:
    pipeline = _pipeline()
    update = _held(pipeline, "ask")
    client = APIClient()
    with _owner(client):
        res = client.post(
            f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/leave",
            HTTP_AUTHORIZATION="Bearer x",
        )
    assert res.json()["update"]["status"] == "left"
    _poll(pipeline, [_item(title="Fixed")])
    assert FeedItemUpdate.objects.count() == 1
    _poll(pipeline, [_item(title="Fixed again")])
    assert FeedItemUpdate.objects.filter(status="settling").count() == 1


# ---- support ------------------------------------------------------------------


@pytest.fixture
def staff(db):
    return UserFactory.create(is_staff=True)


def _support(*, turn_on: bool) -> None:
    SupportAccess.objects.create(
        wallet_address=WALLET,
        enabled=True,
        can_create=True,
        can_turn_on=turn_on,
    )


def _support_put(pipeline: FeedPipeline, staff, choice: str):
    client = APIClient()
    with mock.patch("permapress_api.auto_publish.views.feed_items", return_value=[]):
        return client.put(
            f"/api/auto-publish/pipelines/{pipeline.pk}",
            {
                "feedUrl": pipeline.feed_url,
                "mappingDocument": MAPPING,
                "enabled": False,
                "onItemChange": choice,
            },
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {_support_token(staff.pk)}",
        )


@pytest.fixture
def support_tokens(settings):
    settings.SUPPORT_JWT_SECRET = "support-test-secret"  # noqa: S105


@pytest.mark.django_db
def test_support_may_ask_or_leave_with_support_access(
    premium,
    staff,
    support_tokens,
) -> None:
    _support(turn_on=False)
    pipeline = _pipeline(enabled=False, on_item_change="publish")
    res = _support_put(pipeline, staff, "ask")
    assert res.status_code == status.HTTP_200_OK, res.json()
    pipeline.refresh_from_db()
    assert pipeline.on_item_change == "ask"
    change = FeedPipelineChange.objects.get(pipeline=pipeline)
    assert change.fields == ["on_item_change"]


@pytest.mark.django_db
def test_support_needs_turn_on_to_publish_updates(
    premium,
    staff,
    support_tokens,
) -> None:
    _support(turn_on=False)
    pipeline = _pipeline(enabled=False, on_item_change="ask")
    res = _support_put(pipeline, staff, "publish")
    assert res.status_code == status.HTTP_403_FORBIDDEN
    assert res.json()["error"] == "support_updates_off"
    SupportAccess.objects.filter(wallet_address=WALLET).update(can_turn_on=True)
    assert _support_put(pipeline, staff, "publish").status_code == status.HTTP_200_OK


@pytest.mark.django_db
def test_support_cannot_change_the_setting_on_a_running_feed(
    premium,
    staff,
    support_tokens,
) -> None:
    _support(turn_on=True)
    pipeline = _pipeline(enabled=True, on_item_change="ask")
    client = APIClient()
    res = client.put(
        f"/api/auto-publish/pipelines/{pipeline.pk}",
        {
            "feedUrl": pipeline.feed_url,
            "mappingDocument": MAPPING,
            "enabled": True,
            "onItemChange": "publish",
        },
        format="json",
        HTTP_AUTHORIZATION=f"Bearer {_support_token(staff.pk)}",
    )
    assert res.status_code == status.HTTP_409_CONFLICT
    assert res.json()["error"] == "support_feed_is_on"


@pytest.mark.django_db
def test_only_the_owner_releases_a_hold_over_their_edit(
    premium,
    grant,
    staff,
    support_tokens,
) -> None:
    _support(turn_on=True)
    pipeline = _pipeline()
    update = _held(pipeline, "owner_edited")
    client = APIClient()
    res = client.post(
        f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/publish",
        HTTP_AUTHORIZATION=f"Bearer {_support_token(staff.pk)}",
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.HELD


@pytest.mark.django_db
def test_support_publishes_a_shrink_hold_with_turn_on_and_a_grant(
    premium,
    grant,
    staff,
    support_tokens,
    publish_delay,
) -> None:
    _support(turn_on=True)
    pipeline = _pipeline()
    update = _held(pipeline, "shrank")
    client = APIClient()
    res = client.post(
        f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/publish",
        HTTP_AUTHORIZATION=f"Bearer {_support_token(staff.pk)}",
    )
    assert res.status_code == status.HTTP_200_OK, res.json()
    assert FeedPipelineChange.objects.get(pipeline=pipeline).fields == [
        "published_update",
    ]


@pytest.mark.django_db
def test_support_without_turn_on_cannot_publish_a_held_change(
    premium,
    grant,
    staff,
    support_tokens,
) -> None:
    _support(turn_on=False)
    pipeline = _pipeline()
    update = _held(pipeline, "shrank")
    client = APIClient()
    res = client.post(
        f"/api/auto-publish/pipelines/{pipeline.pk}/updates/{update.pk}/publish",
        HTTP_AUTHORIZATION=f"Bearer {_support_token(staff.pk)}",
    )
    assert res.status_code == status.HTTP_403_FORBIDDEN


@pytest.mark.django_db
def test_settle_updates_skips_on_leave_it() -> None:
    pipeline = _pipeline()
    run = _sealed(pipeline, _item())
    update = FeedItemUpdate.objects.create(
        run=run,
        raw_item=_item(title="x"),
        changed_at=timezone.now() - timedelta(hours=1),
    )
    pipeline.on_item_change = "leave"
    pipeline.save()
    settle_updates(pipeline, timezone.now())
    update.refresh_from_db()
    assert update.status == FeedItemUpdate.Status.SKIPPED
