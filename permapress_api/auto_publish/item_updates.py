"""
Items that change in the feed after Auto-publish published them (0269).

A poll compares each published item's normalized source with what the last Publish
used. A change waits until the item has been unchanged for the settle window, then
publishes as a `patch` onto the post's current version, waits in Needs you, or is
left, by the pipeline's `on_item_change`. Some changes wait in Needs you whatever
the setting: a body that shrinks by more than half, a post changed in PermaPress
since Auto-publish published it, and every change from a poll that changed more
than five items.

A change that may publish also needs its feed's site to link back (0345). When the last
pass is over a day old it waits in ``checking``: ``admit_update`` asks for the check
that new items share, and queues or holds the update by what it finds.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta
from html.parser import HTMLParser
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit
from urllib.parse import urlunsplit

from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import IntegrityError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.derive_assemble import source_value
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.grants import session_key_for_publish
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.publish_client import UpdateRefusedError
from permapress_api.auto_publish.publish_client import lookup_nonce_key
from permapress_api.auto_publish.publish_client import publish_update_bag
from permapress_api.auto_publish.publish_client import read_block
from permapress_api.auto_publish.run_claims import window_start
from permapress_api.auto_publish.run_sweep import GOES_ON_FOR
from permapress_api.auto_publish.run_sweep import REQUEUE_EXPIRES_S
from permapress_api.auto_publish.run_sweep import SETTLE_BATCH
from permapress_api.auto_publish.run_sweep import SWEEP_BATCH
from permapress_api.auto_publish.services import compose_property_bag
from permapress_api.auto_publish.services import held_sentence
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import missing_required
from permapress_api.auto_publish.services import pipeline_mapping_document
from permapress_api.auto_publish.turns import NOTHING_BUSY
from permapress_api.auto_publish.turns import Busy
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.features import feature_on

if TYPE_CHECKING:
    from django.db.models import QuerySet

logger = logging.getLogger(__name__)

FLAG = "feed-item-updates"

ON_CHANGE_PUBLISH = "publish"
ON_CHANGE_ASK = "ask"
ON_CHANGE_LEAVE = "leave"
ON_CHANGE_CHOICES = (ON_CHANGE_PUBLISH, ON_CHANGE_ASK, ON_CHANGE_LEAVE)

# Provisional values, to be checked against real feeds (0269).
SHRINK_RATIO = 0.5
MANY_CHANGES = 5

# Never sent in an update. The publication is fixed when the pipeline is saved. A
# slug is derived from the title, and a corrected headline must not move the post's
# address.
NEVER_PATCHED = frozenset({"publication", "slug"})

Status = FeedItemUpdate.Status
Hold = FeedItemUpdate.Hold

# Queued or on its way out: only a worker or the sweep moves it.
SENDING = (Status.AWAITING_SIGNER, Status.PUBLISHING)

# Failed, or stopped by the link check, with a try behind it that may yet land. Trying
# it again sends the same patch under the same key, and nothing closes it as unsent.
MAY_STILL_LAND = Q(needs_check=True) | (
    Q(nonce_from_block__isnull=False)
    & (Q(status__in=(Status.FAILED, Status.CHECKING)) | Q(hold_reason=Hold.LINK))
)

# Holds only the owner releases: the update would replace their own edit, or might.
OWNER_ONLY_HOLDS = frozenset({Hold.OWNER_EDITED, Hold.HEAD_UNKNOWN})

WENT_BACK = "The feed went back to the published version."
LEAVE_IS_ON = "When an item changes in the feed is set to Leave it."
OFF_AT_TURN_ON = "Auto-publish was off when this changed."
NOTHING_CHANGED = "Nothing the post shows changed."
UNPUBLISHED = "You unpublished this post. An update never publishes it again."
NOTHING_SENT = (
    "PermaPress stopped before publishing this update. Nothing went out, so Try again "
    "starts clean."
)
MAY_HAVE_GONE = (
    "PermaPress stopped while publishing this update, and it hasn't appeared on the "
    "chain. Try again checks again before publishing, so it can't go out twice."
)
STRANDED = {
    "none": MAY_HAVE_GONE,
    "partial": (
        "Only part of this update went out before PermaPress stopped. Try again sends "
        "the rest."
    ),
    "reverted": (
        "The chain refused this update, so the post is unchanged. Try again sends it "
        "again."
    ),
}
LOOKUP_FAILED = "Couldn't check whether this update was published: {exc}"
FEED_OFF = "Auto-publish was turned off before this update went out."
TOO_OLD = (
    "This update waited more than a day to publish, so PermaPress took it out of the "
    "queue."
)
MOVED = "This change moved on since you opened it. Reload to see where it is."


def settle_seconds() -> int:
    return int(settings.FEED_UPDATE_SETTLE_SECONDS)


def new_feed_on_change() -> str:
    """
    What a new pipeline does when an item changes: publish an update (0269). Made
    where the feature is dark, it asks, as pipelines from before 0269 do: its owner was
    never offered the choice.
    """
    return ON_CHANGE_PUBLISH if feature_on(FLAG) else ON_CHANGE_ASK


# ---- normalized source ---------------------------------------------------------

_SPACE_RE = re.compile(r"\s+")
_MARKUP_RE = re.compile(r"<[a-zA-Z/!]")
_MEDIA_ATTRS = {"img": "src", "source": "src", "video": "src", "audio": "src"}
# Feed fields that say an item was edited; read for maps that extract the page (0113).
UPDATED_FIELDS = ("updated", "atom:updated", "dc:modified")


def _without_query(url: str) -> str:
    """A media URL without its query or fragment: CDN signatures and tracking."""
    parts = urlsplit(url.strip())
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path, "", ""))


class _TextAndMedia(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.text: list[str] = []
        self.media: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = _MEDIA_ATTRS.get(tag)
        if attr is None:
            return
        for name, value in attrs:
            if name == attr and value:
                self.media.append(_without_query(value))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


def html_text(value: str) -> str:
    """The text markup parses to, whitespace collapsed."""
    parser = _TextAndMedia()
    parser.feed(value)
    parser.close()
    return _SPACE_RE.sub(" ", " ".join(parser.text)).strip()


def normalize_value(value: str) -> str:
    """
    One source value as a change is read. Markup that parses to the same text and
    media, whitespace, and query strings on media URLs don't count (0269).
    """
    value = value.strip()
    if not value:
        return ""
    if re.match(r"^https?://\S+$", value):
        return _without_query(value)
    if _MARKUP_RE.search(value):
        parser = _TextAndMedia()
        parser.feed(value)
        parser.close()
        text = _SPACE_RE.sub(" ", " ".join(parser.text)).strip()
        if parser.media:
            return f"{text}\n[media] {' '.join(parser.media)}"
        return text
    return _SPACE_RE.sub(" ", value)


def item_source(
    mapping_document: dict[str, Any],
    raw_item: dict[str, Any],
) -> dict[str, str]:
    """
    The source fields the saved map reads, normalized, by the property each feeds.
    A map that extracts the page also reads the item's updated date: the page is
    fetched again only when the item changes in the feed.
    """
    source: dict[str, str] = {}
    extracts = False
    for entry in mapping_document.get("mappings") or []:
        if not isinstance(entry, dict):
            continue
        source_id = entry.get("sourceId")
        prop = entry.get("propertyName")
        if not isinstance(source_id, str) or not isinstance(prop, str):
            continue
        if entry.get("resolve") == "extract":
            extracts = True
        source[prop] = normalize_value(source_value(raw_item, source_id))
    if extracts:
        for field in UPDATED_FIELDS:
            value = source_value(raw_item, field)
            if value:
                source[f"[{field}]"] = value.strip()
    return source


def changed_fields(before: dict[str, str], after: dict[str, str]) -> list[str]:
    return sorted(
        k for k in set(before) | set(after) if before.get(k, "") != after.get(k, "")
    )


def _bag_value_key(value: Any) -> Any:
    if isinstance(value, str):
        return normalize_value(value)
    return value


def _empty(value: Any) -> bool:
    return (
        value is None or (isinstance(value, str) and not value.strip()) or value == []
    )


def patch_for(previous: dict[str, Any] | None, bag: dict[str, Any]) -> dict[str, Any]:
    """
    The properties an update sends: those whose mapped value differs from what the
    last Publish used. A value the feed emptied is kept as published: retracting a
    property takes a revoke, which a publish automation key can't send (Seed ADR 0021).
    """
    patch: dict[str, Any] = {}
    for key, value in bag.items():
        if key in NEVER_PATCHED or _empty(value):
            continue
        if previous is not None and _bag_value_key(previous.get(key)) == _bag_value_key(
            value,
        ):
            continue
        patch[key] = value
    return patch


def shrank(previous: dict[str, Any] | None, bag: dict[str, Any]) -> bool:
    """The body lost more than half its text."""
    if previous is None:
        return False
    before = previous.get("html")
    after = bag.get("html")
    if not isinstance(before, str) or not isinstance(after, str):
        return False
    before_len = len(html_text(before))
    return before_len > 0 and len(html_text(after)) < before_len * SHRINK_RATIO


# ---- poll --------------------------------------------------------------------


def run_source_item(run: FeedItemRun) -> dict[str, Any]:
    """The feed item a change is read against; raw_item for runs sealed before 0269."""
    if isinstance(run.source_item, dict):
        return run.source_item
    return run.raw_item or {}


def run_base_source(
    run: FeedItemRun,
    mapping_document: dict[str, Any],
) -> dict[str, str]:
    """The run's source item read through the current map."""
    return item_source(mapping_document, run_source_item(run))


def _sealed_runs(pipeline: FeedPipeline, keys: list[str]) -> dict[str, FeedItemRun]:
    runs = FeedItemRun.objects.filter(
        pipeline=pipeline,
        item_key__in=keys,
        status=FeedItemRun.Status.SEALED,
    ).exclude(seed_uid="")
    return {run.item_key: run for run in runs}


def _last_updates(runs: list[FeedItemRun]) -> dict[int, FeedItemUpdate]:
    """Each run's newest update. An open one is always the newest: none is opened
    while another is open."""
    return {
        update.run_id: update
        for update in FeedItemUpdate.objects.filter(run__in=runs).order_by("pk")
    }


def _move(update: FeedItemUpdate, **fields: Any) -> bool:
    """
    Save ``fields`` if the update is still as it was read. False when a poll, the owner
    or a worker moved it first: it is theirs, so write nothing.
    """
    moved = FeedItemUpdate.objects.filter(
        pk=update.pk,
        status=update.status,
        hold_reason=update.hold_reason,
        changed_at=update.changed_at,
    ).update(**fields)
    if not moved:
        return False
    for name, value in fields.items():
        setattr(update, name, value)
    return True


def _settled_for(update: FeedItemUpdate) -> bool:
    """A closed change that isn't opened again until the item changes: it failed, and
    waits for Try again, or its post was unpublished."""
    return update.status == Status.FAILED or (
        update.status == Status.SKIPPED and update.error == UNPUBLISHED
    )


def _first_seen_in_feed(run: FeedItemRun, item: dict[str, Any]) -> bool:
    """A Re-publish read the post from its page, so the item as the feed first shows it
    is what later changes are read against, not a change itself."""
    if run.migration_id is None or run.source_item is not None:
        return False
    run.source_item = item
    run.save(update_fields=["source_item"])
    return True


def _may_still_land(update: FeedItemUpdate) -> bool:
    """``MAY_STILL_LAND`` for an update already read."""
    return update.needs_check or (
        update.nonce_from_block is not None
        and (
            update.status in (Status.FAILED, Status.CHECKING)
            or update.hold_reason == Hold.LINK
        )
    )


# What a change is before anything of it goes out, or once it has stopped.
NOT_ON_ITS_WAY = (Status.SETTLING, Status.CHECKING, Status.HELD, Status.FAILED)


def _went_back(update: FeedItemUpdate | None) -> None:
    """The feed shows what was published again. The change goes, unless a try of it may
    have landed."""
    if update is None:
        return
    if update.status in NOT_ON_ITS_WAY and not _may_still_land(update):
        _move(update, status=Status.SKIPPED, hold_reason="", error=WENT_BACK)


def _changed_again(
    update: FeedItemUpdate,
    item: dict[str, Any],
    fields: list[str],
    now: datetime,
) -> bool:
    values: dict[str, Any] = {
        "raw_item": item,
        "changed_fields": fields,
        "changed_at": now,
    }
    if update.status == Status.CHECKING or (
        update.status == Status.HELD and update.hold_reason not in OWNER_ONLY_HOLDS
    ):
        # It settles again and its holds are read anew. What the owner agreed to was the
        # text before this.
        values |= {
            "status": Status.SETTLING,
            "hold_reason": "",
            "many_at": None,
            "error": "",
            "released": False,
            "override_head": False,
        }
    return _move(update, **values)


def _read_change(
    run: FeedItemRun,
    item: dict[str, Any],
    update: FeedItemUpdate | None,
    mapping_document: dict[str, Any],
    now: datetime,
) -> FeedItemUpdate | None:
    """The update this poll opened or moved for one published item, or None. `update`
    is the run's newest."""
    if _first_seen_in_feed(run, item):
        return None
    current = item_source(mapping_document, item)
    base = run_base_source(run, mapping_document)
    if current == base:
        _went_back(update)
        return None
    fields = changed_fields(base, current)
    is_open = update is not None and update.status in FeedItemUpdate.OPEN_STATUSES
    if update is not None and (is_open or _settled_for(update)):
        if item_source(mapping_document, update.raw_item) == current:
            return None
        if is_open:
            return update if _changed_again(update, item, fields, now) else None
    try:
        with transaction.atomic():
            return FeedItemUpdate.objects.create(
                run=run,
                raw_item=item,
                changed_fields=fields,
                first_seen_at=now,
                changed_at=now,
            )
    except IntegrityError:
        return None


def track_item_changes(
    pipeline: FeedPipeline,
    items: list[tuple[str, dict[str, Any]]],
    now: datetime,
) -> list[FeedItemUpdate]:
    """
    Read this poll's items against the runs that published them. Opens an update for
    each new change and restarts the settle clock of one that changed again. More
    than five changed in one poll holds all of them (0269). Returns those touched.
    """
    if not feature_on(FLAG):
        return []
    if pipeline.on_item_change == ON_CHANGE_LEAVE:
        return []
    mapping_document = pipeline_mapping_document(pipeline)
    # By key, so an item a feed lists twice is read once.
    in_feed = dict(items)
    runs = _sealed_runs(pipeline, list(in_feed))
    last = _last_updates(list(runs.values()))
    touched: list[FeedItemUpdate] = []
    for key, run in runs.items():
        update = last.get(run.pk)
        if update is not None and (
            update.status in SENDING
            or (update.status == Status.CHECKING and _may_still_land(update))
        ):
            # The next poll after it seals reads the item against what it published.
            continue
        read = _read_change(run, in_feed[key], update, mapping_document, now)
        if read is not None:
            touched.append(read)

    if len(touched) > MANY_CHANGES:
        for update in touched:
            if update.status == Status.SETTLING:
                _move(update, status=Status.HELD, hold_reason=Hold.MANY, many_at=now)
    return touched


def settle_updates(pipeline: FeedPipeline, now: datetime) -> list[FeedItemUpdate]:
    """Settle every update of this pipeline unchanged for the settle window."""
    if not feature_on(FLAG):
        return []
    cutoff = now - timedelta(seconds=settle_seconds())
    due = FeedItemUpdate.objects.filter(
        run__pipeline=pipeline,
        status=Status.SETTLING,
        changed_at__lte=cutoff,
    ).select_related("run__pipeline", "run__migration")
    return [settle_update(update, now=now) for update in due]


def previous_bag(update: FeedItemUpdate) -> dict[str, Any] | None:
    """The bag the post's last Publish from this item used."""
    run = update.run
    return run.property_bag if isinstance(run.property_bag, dict) else None


def settle_update(
    update: FeedItemUpdate,
    *,
    now: datetime | None = None,
    release: bool = False,
) -> bool:
    """
    Map the changed item and decide: publish, hold, or nothing to do. `release` is
    the owner's (or support's) Publish update: the Ask me, shrink and many holds
    don't apply, and an owner's release also skips the head check. False when the
    update moved while its item was mapped: nothing was saved.
    """

    now = now or timezone.now()
    run = update.run
    pipeline = run.pipeline
    if pipeline.on_item_change == ON_CHANGE_LEAVE and not release:
        return _move(update, status=Status.SKIPPED, error=LEAVE_IS_ON)
    try:
        mapping_document = pipeline_mapping_document(pipeline)
        bag = compose_property_bag(pipeline, update.raw_item, migration=run.migration)
    except SoftTimeLimitExceeded:
        # The poll ran out of time, not this item: the next poll settles it.
        raise
    except Exception as exc:
        logger.exception("settle_update failed for update %s", update.pk)
        return _move(
            update,
            settled_at=now,
            status=Status.FAILED,
            hold_reason="",
            error=str(exc)[:2000],
        )
    mapped: dict[str, Any] = {"settled_at": now, "property_bag": bag, "error": ""}
    missing = missing_required(bag, update.raw_item, mapping_document)
    if missing:
        return _move(
            update,
            **mapped
            | {
                "patch": None,
                "status": Status.HELD,
                "hold_reason": Hold.MISSING,
                "error": held_sentence(missing, update.raw_item, mapping_document),
            },
        )
    previous = previous_bag(update)
    mapped["patch"] = patch_for(previous, bag)
    if not mapped["patch"]:
        skipped = {
            "status": Status.SKIPPED,
            "hold_reason": "",
            "error": NOTHING_CHANGED,
        }
        moved = _move(update, **mapped | skipped)
        if moved:
            _advance_source(run, update)
        return moved
    hold = _hold_for(update, bag, release=release)
    if hold:
        return _move(update, **mapped, status=Status.HELD, hold_reason=hold)
    if update.nonce_from_block is not None:
        # An earlier try went out, or may have, with another patch: what lands under
        # its key says nothing about this one.
        mapped |= {
            "publish_try": update.publish_try + 1,
            "nonce_from_block": None,
            "nonce_sender": "",
        }
    return _publish_or_check(update, now, released=release, **mapped)


def _hold_for(update: FeedItemUpdate, bag: dict[str, Any], *, release: bool) -> str:
    """Why a mapped change waits for the owner, or "" when it may publish."""
    run = update.run
    if not release and shrank(previous_bag(update), bag):
        return Hold.SHRANK
    if run.head is None and not update.override_head:
        return Hold.HEAD_UNKNOWN
    if not release and run.pipeline.on_item_change == ON_CHANGE_ASK:
        return Hold.ASK
    return ""


def _publish_or_check(update: FeedItemUpdate, now: datetime, **fields: Any) -> bool:
    """Queue the update to publish, or have it wait while its feed's site is read. Runs
    in a poll or a request, so the site is read by a worker."""
    said = feed_links.verdict(update.run.pipeline, now, checked=False)
    if said.answer is feed_links.Answer.PUBLISH:
        return _queue(update, now, **fields)
    waiting = {
        "status": Status.CHECKING,
        "hold_reason": "",
        "error": "",
        "queued_at": now,
    }
    if not _move(update, **fields | waiting):
        return False
    send_to_admit(update.pk)
    return True


def _queue(update: FeedItemUpdate, now: datetime, **fields: Any) -> bool:
    """Queue the update to publish."""
    queued = {
        "status": Status.AWAITING_SIGNER,
        "hold_reason": "",
        "error": "",
        "queued_at": now,
    }
    if not _move(update, **fields | queued):
        return False
    send_to_publish(update.pk)
    return True


def send_to_publish(update_id: int) -> None:
    """Send the update to the publish worker once it is committed, as queue_mapping
    does a run. The sweep sends another when the broker doesn't take it."""
    from permapress_api.auto_publish.tasks import publish_feed_item_update  # noqa: PLC0415

    transaction.on_commit(
        lambda: publish_feed_item_update.delay(update_id),
        robust=True,
    )


def send_to_admit(update_id: int) -> None:
    """As send_to_publish, for an update that waits for the link check."""
    from permapress_api.auto_publish.tasks import admit_feed_item_update  # noqa: PLC0415

    transaction.on_commit(
        lambda: admit_feed_item_update.delay(update_id),
        robust=True,
    )


def _advance_source(run: FeedItemRun, update: FeedItemUpdate) -> None:
    """The next change is read against the item this update read."""
    run.source_item = update.raw_item
    run.save(update_fields=["source_item"])


# ---- owner and support actions ---------------------------------------------------


class UpdateActionRefusedError(ValueError):
    """The update can't do that; the message is the author-facing sentence."""


def publish_held_update(update: FeedItemUpdate, *, by_owner: bool) -> FeedItemUpdate:
    """
    Publish update on a held change, or Try again on a failed one. A hold over the
    owner's own edit (or one we can't rule out) is the owner's alone; the views check
    support's Turn on and grant.
    """
    if update.status not in (Status.HELD, Status.FAILED):
        msg = "Only a change that is waiting for you or failed can be published."
        raise UpdateActionRefusedError(msg)
    if not update.run.pipeline.enabled:
        msg = "Turn on Auto-publish to publish this update."
        raise UpdateActionRefusedError(msg)
    if update.needs_check:
        msg = "Support needs to check what was published for this change first."
        raise UpdateActionRefusedError(msg)
    if FeedItemUpdate.objects.filter(run=update.run, pk__gt=update.pk).exists():
        # Publishing it would put older text over what came after.
        msg = "This item changed again since, so this change can't be published."
        raise UpdateActionRefusedError(msg)
    if update.hold_reason in OWNER_ONLY_HOLDS:
        if not by_owner:
            msg = "Only the owner can publish over an edit made in PermaPress."
            raise UpdateActionRefusedError(msg)
        if not _move(update, override_head=True):
            raise UpdateActionRefusedError(MOVED)
    if _may_still_land(update):
        # A try may have gone out with this patch, so the same patch goes again under
        # the same key: whichever lands is this change.
        moved = _publish_or_check(update, timezone.now(), released=True)
    else:
        moved = settle_update(update, release=True)
    if not moved:
        raise UpdateActionRefusedError(MOVED)
    return update


def leave_update(update: FeedItemUpdate) -> FeedItemUpdate:
    """Leave it: the post keeps what it has until the item changes again."""
    waits = update.status == Status.CHECKING and not _may_still_land(update)
    if not waits and update.status not in (Status.SETTLING, Status.HELD):
        msg = "This change is already publishing or done."
        raise UpdateActionRefusedError(msg)
    if not _move(update, status=Status.LEFT):
        raise UpdateActionRefusedError(MOVED)
    _advance_source(update.run, update)
    return update


def record_turn_on_baseline(
    pipeline: FeedPipeline,
    items: list[dict[str, Any]],
) -> None:
    """
    At Turn on, the current source of every published item still in the feed is its
    baseline (0269, 0149): a change made while off is missed, and the next one carries
    it. A change still settling or held from before is dropped with it.
    """

    by_key = {item_key_for(item): item for item in items if isinstance(item, dict)}
    for key, run in _sealed_runs(pipeline, list(by_key)).items():
        run.source_item = by_key[key]
        run.save(update_fields=["source_item"])
    # A failed one that never went out would put text from before over the post.
    FeedItemUpdate.objects.filter(
        run__pipeline=pipeline,
        status__in=NOT_ON_ITS_WAY,
    ).exclude(MAY_STILL_LAND).update(status=Status.SKIPPED, error=OFF_AT_TURN_ON)


def update_preview(
    pipeline: FeedPipeline,
    raw_item: dict[str, Any],
) -> dict[str, Any] | None:
    """
    For Run test on an item already published: which fields differ and what the
    saved settings would do with them. None when the item isn't published here.
    """

    if not feature_on(FLAG):
        return None
    run = _sealed_runs(pipeline, [item_key_for(raw_item)]).get(item_key_for(raw_item))
    if run is None:
        return None
    mapping_document = pipeline_mapping_document(pipeline)
    fields = changed_fields(
        run_base_source(run, mapping_document),
        item_source(mapping_document, raw_item),
    )
    if not fields:
        action = "none"
    elif pipeline.on_item_change == ON_CHANGE_LEAVE:
        action = "leave"
    elif pipeline.on_item_change == ON_CHANGE_ASK:
        action = "ask"
    else:
        action = "publish"
    return {
        "publishedAt": run.created_at.isoformat(),
        "seedUid": run.seed_uid,
        "changedFields": fields,
        "action": action,
    }


# ---- publish ------------------------------------------------------------------


def _moved_at(status: str) -> str:
    """The field that says when an update of this status last moved."""
    return "publishing_at" if status == Status.PUBLISHING else "queued_at"


@dataclass(frozen=True)
class UpdateClaim:
    """A worker's claim on a publishing or checking update, as run_claims.Claim is on a
    run: every write needs it, so a worker the sweep took for dead writes and sends
    nothing."""

    update_id: int
    at: datetime
    status: str = Status.PUBLISHING

    def rows(self) -> QuerySet[FeedItemUpdate]:
        return FeedItemUpdate.objects.filter(
            pk=self.update_id,
            status=self.status,
            **{_moved_at(self.status): self.at},
        )

    def held(self) -> bool:
        return self.rows().exists()

    def write(self, update: FeedItemUpdate, **fields: Any) -> bool:
        if not self.rows().update(**fields):
            return False
        for name, value in fields.items():
            setattr(update, name, value)
        return True

    def close(self, update: FeedItemUpdate, status: str, error: str) -> bool:
        return self.write(update, status=status, error=error[:2000])


def claim_update(update_id: int) -> UpdateClaim | None:
    at = timezone.now()
    claimed = FeedItemUpdate.objects.filter(
        pk=update_id,
        status=Status.AWAITING_SIGNER,
    ).update(status=Status.PUBLISHING, publishing_at=at)
    return UpdateClaim(update_id, at) if claimed else None


def claim_checking(update_id: int) -> UpdateClaim | None:
    """Take an update that waits for the link check. The latest worker has it: an
    earlier one's writes then do nothing."""
    at = timezone.now()
    claimed = FeedItemUpdate.objects.filter(
        pk=update_id,
        status=Status.CHECKING,
    ).update(queued_at=at)
    return UpdateClaim(update_id, at, Status.CHECKING) if claimed else None


def _claimed(update_id: int) -> FeedItemUpdate | None:
    return (
        FeedItemUpdate.objects.select_related("run__pipeline")
        .filter(pk=update_id)
        .first()
    )


def _pin_update_nonce_key(
    update: FeedItemUpdate,
    sender: str,
    claim: UpdateClaim,
) -> int | None:
    """As services._pin_nonce_key, for an update's own key."""
    if update.nonce_from_block is not None and update.nonce_sender == sender:
        return update.nonce_from_block
    block = read_block()
    saved = claim.write(update, nonce_from_block=block, nonce_sender=sender)
    return block if saved else None


def _record_sealed(update: FeedItemUpdate, head: dict[str, str] | None) -> None:
    """Mark the update sealed, whoever holds its claim, once: it is on the chain."""
    with transaction.atomic():
        recorded = (
            FeedItemUpdate.objects.filter(pk=update.pk)
            .exclude(status=Status.SEALED)
            .update(
                status=Status.SEALED,
                hold_reason="",
                sealed_at=timezone.now(),
                error="",
            )
        )
        if not recorded:
            return
        run = update.run
        run.source_item = update.raw_item
        run.property_bag = update.property_bag
        run.head = head if isinstance(head, dict) else None
        run.save(update_fields=["source_item", "property_bag", "head"])


def _apply_update_landed(
    update: FeedItemUpdate,
    landed: dict[str, Any],
    claim: UpdateClaim,
    *,
    from_publish: bool = False,
) -> bool:
    """True when what landed under the key settles the update, or the claim is lost."""
    outcome = landed["outcome"]
    if outcome == "sealed":
        _record_sealed(update, landed.get("head"))
        return True
    if outcome == "needs_check" or (outcome == "partial" and from_publish):
        # `partial` from a lookup goes on: a publish under the same key sends the rest.
        error = landed.get("error") or "What landed can't be matched to this change."
        claim.write(
            update,
            status=Status.FAILED,
            needs_check=True,
            error=error[:2000],
        )
        logger.warning("update %s needs a person: %s", update.pk, error)
        return True
    if outcome == "reverted":
        # The revert attested nothing but spent the key.
        return not claim.write(
            update,
            publish_try=update.publish_try + 1,
            nonce_from_block=None,
            nonce_sender="",
        )
    return False


def _look_up(update: FeedItemUpdate) -> dict[str, Any]:
    assert update.nonce_from_block is not None
    return lookup_nonce_key(
        managed_address=update.nonce_sender,
        nonce_key=update.nonce_key,
        from_block=update.nonce_from_block,
        kind="update",
        seed_uid=update.run.seed_uid,
    )


def _skip_if_other_chain(update: FeedItemUpdate, claim: UpdateClaim) -> bool:
    chain_id = update.run.pipeline.chain_id
    if chain_id == current_chain_id():
        return False
    claim.close(update, Status.SKIPPED, f"This feed publishes on chain {chain_id}.")
    return True


def _skip_premium_lapsed(update: FeedItemUpdate, claim: UpdateClaim) -> bool:
    if wallet_is_premium(update.run.pipeline.wallet_address):
        return False
    claim.close(update, Status.SKIPPED, "Premium lapsed")
    return True


# ---- the link back (0345) ---------------------------------------------------------


def admit_update(update_id: int, *, link_checked: bool = False) -> None:
    """
    Send on an update that waits in ``checking``: queue it, leave it to wait for a check
    or another read, or hold it. As services.map_run with feed_links.admit, for a
    changed item. A Re-publish's post is no exception: 0321's check covered the text its
    owner signed for, and this text came from the feed.

    ``link_checked``: its feed's site has been read since the update began to wait.
    """
    claim = claim_checking(update_id)
    if claim is None:
        return
    update = _claimed(update_id)
    if update is None or _skip_if_other_chain(update, claim):
        return
    # Before the link: a try that landed is published whatever the site says now.
    if _settle_earlier_try(update, claim) or _skip_premium_lapsed(update, claim):
        return
    if not update.run.pipeline.enabled:
        claim.close(update, Status.FAILED, FEED_OFF)
        return
    if _setting_changed(update, claim):
        return
    _follow_link(update, claim, link_checked=link_checked)


def _settle_earlier_try(update: FeedItemUpdate, claim: UpdateClaim) -> bool:
    """True when an earlier try settles the update, or the chain can't say yet."""
    if update.nonce_from_block is None:
        return False
    try:
        landed = _look_up(update)
    except Exception as exc:
        logger.exception("nonce key lookup failed for update %s", update.pk)
        claim.close(update, Status.FAILED, LOOKUP_FAILED.format(exc=exc))
        return True
    return _apply_update_landed(update, landed, claim)


def _setting_changed(update: FeedItemUpdate, claim: UpdateClaim) -> bool:
    """The owner chose Leave it or Ask me while the update waited."""
    if update.released:
        return False
    setting = update.run.pipeline.on_item_change
    if setting == ON_CHANGE_LEAVE:
        claim.close(update, Status.SKIPPED, LEAVE_IS_ON)
        return True
    if setting == ON_CHANGE_ASK:
        claim.write(update, status=Status.HELD, hold_reason=Hold.ASK, error="")
        return True
    return False


def _follow_link(
    update: FeedItemUpdate,
    claim: UpdateClaim,
    *,
    link_checked: bool,
) -> None:
    now = timezone.now()
    pipeline = update.run.pipeline
    said = feed_links.verdict(pipeline, now, checked=link_checked)
    if said.answer is feed_links.Answer.PUBLISH:
        queued = {"status": Status.AWAITING_SIGNER, "error": "", "queued_at": now}
        if claim.write(update, **queued):
            send_to_publish(update.pk)
        return
    assert said.link is not None
    if said.answer is feed_links.Answer.HOLD:
        held = {"status": Status.HELD, "hold_reason": Hold.LINK}
        if claim.write(update, **held, error=said.sentence):
            feed_links.email_first_hold(said.link, pipeline, now)
    elif said.answer is feed_links.Answer.LATER:
        claim.write(update, error=said.sentence)
    elif claim.held():
        feed_links.ask_for_check(said.link)


def publish_update(update_id: int) -> bool:
    """Claim one update and publish it. False, and nothing sent, when it isn't queued.

    Workers don't call this: they publish under a turn (``turns.take``).
    """
    claim = claim_update(update_id)
    if claim is None:
        return False
    publish_claimed_update(update_id, claim)
    return True


def publish_claimed_update(update_id: int, claim: UpdateClaim) -> None:
    """Publish a claimed change as a `patch` onto the post."""
    update = _claimed(update_id)
    if update is None:
        return
    pipeline = update.run.pipeline
    if _skip_if_other_chain(update, claim) or _skip_premium_lapsed(update, claim):
        return
    if not update.patch:
        claim.close(update, Status.FAILED, "Missing update")
        return
    grant = get_grant_for_wallet(pipeline.wallet_address)
    if not is_grant_active(grant):
        sentence = "Publish automation grant missing or inactive"
        claim.close(update, Status.FAILED, sentence)
        return
    assert grant is not None
    try:
        _send_update(update, grant, claim)
    except UpdateRefusedError as exc:
        _apply_refusal(update, exc, claim)
    except Exception as exc:
        # A timeout or an unknown outcome keeps the key and its block: the UserOp may
        # still land, and Try again asks the chain before it publishes.
        logger.exception("publish_update failed for update %s", update_id)
        claim.close(update, Status.FAILED, str(exc))


def _apply_refusal(
    update: FeedItemUpdate,
    exc: UpdateRefusedError,
    claim: UpdateClaim,
) -> None:
    """feed-publish read the post and sent nothing."""
    if exc.code == "HEAD_CHANGED":
        hold = {"status": Status.HELD, "hold_reason": Hold.OWNER_EDITED, "error": ""}
        claim.write(update, **hold)
    elif exc.code == "UNPUBLISHED":
        claim.close(update, Status.SKIPPED, UNPUBLISHED)
    else:
        claim.close(update, Status.FAILED, str(exc))


def _send_update(
    update: FeedItemUpdate,
    grant: PublishAutomationGrant,
    claim: UpdateClaim,
) -> None:
    if update.nonce_from_block is not None and _apply_update_landed(
        update,
        _look_up(update),
        claim,
    ):
        return
    run = update.run
    assert update.patch
    session_key = session_key_for_publish(grant)
    # Twice at most: a key found spent by a landed revert moves to the next key.
    for _ in range(2):
        from_block = _pin_update_nonce_key(update, grant.managed_address, claim)
        # Last thing before the send: an update settled meanwhile isn't sent.
        if from_block is None or not claim.held():
            return
        landed = publish_update_bag(
            managed_address=grant.managed_address,
            session_key=session_key,
            seed_uid=run.seed_uid,
            patch=update.patch,
            expect_head=None if update.override_head else run.head,
            nonce_key=update.nonce_key,
            from_block=from_block,
            executor_address=grant.executor_address,
        )
        if _apply_update_landed(update, landed, claim, from_publish=True):
            return
    msg = "Two tries in a row reverted on chain."
    raise RuntimeError(msg)


# ---- what a dead worker left ------------------------------------------------------


def _stranded(status: str, now: datetime) -> QuerySet[FeedItemUpdate]:
    """Updates past the publish window, which no worker can still be on."""
    moved_at = _moved_at(status)
    return (
        FeedItemUpdate.objects.filter(
            status=status,
            run__pipeline__chain_id=current_chain_id(),
            **{f"{moved_at}__lt": window_start(now)},
        )
        .select_related("run__pipeline")
        .order_by(moved_at, "pk")
    )


def update_in_flight(pipeline: FeedPipeline) -> bool:
    """Whether Delete must wait for an update, as it does for a run (0158, 0263)."""
    since = window_start(timezone.now())
    updates = FeedItemUpdate.objects.filter(run__pipeline=pipeline)
    return (
        updates.filter(status=Status.AWAITING_SIGNER, queued_at__gte=since).exists()
        or updates.filter(status=Status.PUBLISHING, publishing_at__gte=since).exists()
    )


def _take_out(update: FeedItemUpdate, now: datetime) -> bool:
    """Fail an update that waited past the publish window and may not go on: its feed is
    off, or it has waited a day. False when it stays in line."""
    assert update.queued_at is not None
    if not update.run.pipeline.enabled:
        reason = FEED_OFF
    elif update.queued_at < now - GOES_ON_FOR:
        reason = TOO_OLD
    else:
        return False
    return _move(update, status=Status.FAILED, error=reason)


def next_update(now: datetime, busy: Busy = NOTHING_BUSY) -> FeedItemUpdate | None:
    """
    The update whose turn it is: the oldest queued in the last 24 hours. As
    ``run_sweep.next_queued``, one whose feed was turned off while it waited past the
    window is taken out and passed over. ``busy`` says only which runs were refused:
    an update goes out alone, so the pick itself waits for every other turn to end.
    """
    line = (
        FeedItemUpdate.objects.filter(
            status=Status.AWAITING_SIGNER,
            queued_at__gte=now - GOES_ON_FOR,
        )
        .exclude(run__in=busy.runs)
        .select_related("run__pipeline")
        # Megabytes each, and the pick needs none of them.
        .defer(
            "property_bag",
            "patch",
            "raw_item",
            "run__property_bag",
            "run__raw_item",
            "run__source_item",
        )
        .order_by("queued_at", "pk")
    )
    while (update := line.first()) is not None:
        assert update.queued_at is not None
        if update.queued_at >= window_start(now) or not _take_out(update, now):
            return update
    return None


def sweep_updates(now: datetime) -> dict[str, int]:
    """
    Updates a dead worker left behind, as run_sweep.sweep does runs: one a worker lost
    asks the chain, and one that waits is taken out when its feed is off or it has
    waited a day. The rest wait for a turn, and sweep's ``turns.wake`` sends their
    messages. One that waits for the link check is sent to ask again, which also paces
    the retries of a site that can't be read (0347). Counts of what it did, under
    sweep's names. Never publishes.
    """
    from permapress_api.auto_publish.tasks import admit_feed_item_update  # noqa: PLC0415
    from permapress_api.auto_publish.tasks import settle_publishing_update  # noqa: PLC0415

    counts = {"queued_again": 0, "failed": 0, "asked": 0}
    for update in _stranded(Status.PUBLISHING, now)[:SETTLE_BATCH]:
        settle_publishing_update.apply_async(
            args=[update.pk],
            expires=REQUEUE_EXPIRES_S,
        )
        counts["asked"] += 1
    for update in _stranded(Status.AWAITING_SIGNER, now)[:SWEEP_BATCH]:
        counts["failed"] += _take_out(update, now)
    for update in _stranded(Status.CHECKING, now)[:SWEEP_BATCH]:
        admit_feed_item_update.apply_async(
            args=[update.pk],
            expires=REQUEUE_EXPIRES_S,
        )
        counts["queued_again"] += 1
    return counts


def settle_stranded_update(update_id: int) -> None:
    """
    Settle a ``publishing`` update whose worker died by what the chain shows under its
    key. It never publishes: whatever hasn't sealed waits for Try again.
    """
    now = timezone.now()
    taken = (
        _stranded(Status.PUBLISHING, now).filter(pk=update_id).update(publishing_at=now)
    )
    update = _claimed(update_id) if taken else None
    if update is None:
        return
    claim = UpdateClaim(update_id, now)
    logger.warning("update %s was left publishing: settling it", update_id)
    if update.nonce_from_block is None:
        # The block is saved before anything is sent, so nothing was.
        claim.close(update, Status.FAILED, NOTHING_SENT)
        return
    try:
        landed = _look_up(update)
    except Exception as exc:
        logger.exception("nonce key lookup failed for update %s", update_id)
        claim.close(update, Status.FAILED, LOOKUP_FAILED.format(exc=exc))
        return
    if not _apply_update_landed(update, landed, claim):
        claim.close(update, Status.FAILED, STRANDED[landed["outcome"]])


# ---- API shape ------------------------------------------------------------------


def update_to_dict(update: FeedItemUpdate) -> dict[str, Any]:

    run = update.run
    mapping_document = pipeline_mapping_document(run.pipeline)
    before = run_base_source(run, mapping_document)
    after = item_source(mapping_document, update.raw_item)
    fields = update.changed_fields or []
    return {
        "id": update.pk,
        "runId": run.pk,
        "itemKey": run.item_key,
        "itemTitle": run.item_title,
        "seedUid": run.seed_uid or None,
        "status": update.status,
        "holdReason": update.hold_reason or None,
        "changedFields": fields,
        # The normalized source either side of the change, for the diff (0254).
        "before": {f: before.get(f, "") for f in fields},
        "after": {f: after.get(f, "") for f in fields},
        "error": update.error or None,
        "firstSeenAt": update.first_seen_at.isoformat(),
        "changedAt": update.changed_at.isoformat(),
        "settledAt": update.settled_at.isoformat() if update.settled_at else None,
        "sealedAt": update.sealed_at.isoformat() if update.sealed_at else None,
        "manyAt": update.many_at.isoformat() if update.many_at else None,
        "needsCheck": update.needs_check,
    }
