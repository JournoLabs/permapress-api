"""Premium RSS feed map API (SPA contract)."""

from __future__ import annotations

import base64
import logging
import re
import uuid
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import urlsplit

import httpx
from django.db import transaction
from django.http import HttpResponse
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.assessment import assess_feed_item
from permapress_api.auto_publish.assessment import failed
from permapress_api.auto_publish.assessment import outcome_fields
from permapress_api.auto_publish.auth import OwnerOrSupportAPIView
from permapress_api.auto_publish.auth import support_refused
from permapress_api.auto_publish.authors import AuthorsRefusedError
from permapress_api.auto_publish.feed_test import ITEM_GONE
from permapress_api.auto_publish.feed_test import ITEM_OUT_OF_TIME
from permapress_api.auto_publish.feed_test import bag_with_file_addresses
from permapress_api.auto_publish.feed_test import feed_xml_for_test
from permapress_api.auto_publish.feed_test import find_item
from permapress_api.auto_publish.fetch_text import FetchTextError
from permapress_api.auto_publish.fetch_text import fetch_text
from permapress_api.auto_publish.grants import GrantRefusedError
from permapress_api.auto_publish.grants import confirm_grant
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import grant_to_dict
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.grants import prepare_grant
from permapress_api.auto_publish.grants import revoke_grant_local
from permapress_api.auto_publish.ingest_client import FetchRefusedError
from permapress_api.auto_publish.ingest_client import classify_url
from permapress_api.auto_publish.ingest_client import extract_article
from permapress_api.auto_publish.ingest_client import fetch_feed_xml
from permapress_api.auto_publish.ingest_client import fetch_remote_file
from permapress_api.auto_publish.ingest_client import parse_feed_xml
from permapress_api.auto_publish.ingest_client import why_unreadable
from permapress_api.auto_publish.item_updates import FLAG as UPDATES_FLAG
from permapress_api.auto_publish.item_updates import ON_CHANGE_CHOICES
from permapress_api.auto_publish.item_updates import ON_CHANGE_PUBLISH
from permapress_api.auto_publish.item_updates import UpdateActionRefusedError
from permapress_api.auto_publish.item_updates import leave_update
from permapress_api.auto_publish.item_updates import new_feed_on_change
from permapress_api.auto_publish.item_updates import publish_held_update
from permapress_api.auto_publish.item_updates import record_turn_on_baseline
from permapress_api.auto_publish.item_updates import update_preview
from permapress_api.auto_publish.item_updates import update_to_dict
from permapress_api.auto_publish.key_removal import check_removal
from permapress_api.auto_publish.key_removal import refresh_open
from permapress_api.auto_publish.key_removal import removal_to_dict
from permapress_api.auto_publish.key_signer import KeySignerError
from permapress_api.auto_publish.media_cache import load_media_blob
from permapress_api.auto_publish.media_cache import store_media_blob
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedItemUpdate
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import OwnerManagedAccount
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.models import SupportRequest
from permapress_api.auto_publish.notifications import FEED_LINK
from permapress_api.auto_publish.notifications import REPUBLISH
from permapress_api.auto_publish.notifications import SUPPORT_CHANGES
from permapress_api.auto_publish.notifications import SUPPORT_REQUESTS
from permapress_api.auto_publish.notifications import preferences_to_dict
from permapress_api.auto_publish.notifications import set_preference
from permapress_api.auto_publish.portfolio_images import portfolio_image_candidates
from permapress_api.auto_publish.portfolio_resolve import resolve_portfolio_url
from permapress_api.auto_publish.publish_when import InvalidPublishWhenError
from permapress_api.auto_publish.publish_when import empty_publish_when
from permapress_api.auto_publish.publish_when import parse_publish_when
from permapress_api.auto_publish.services import CheckRefusedError
from permapress_api.auto_publish.services import RetryRefusedError
from permapress_api.auto_publish.services import SupportRepublishRefusedError
from permapress_api.auto_publish.services import cancel_run
from permapress_api.auto_publish.services import check_now
from permapress_api.auto_publish.services import dry_run_pipeline_item
from permapress_api.auto_publish.services import feed_items
from permapress_api.auto_publish.services import has_run_in_flight
from permapress_api.auto_publish.services import item_key_for
from permapress_api.auto_publish.services import mapping_changed
from permapress_api.auto_publish.services import parse_unassigned_author
from permapress_api.auto_publish.services import pipeline_to_dict
from permapress_api.auto_publish.services import release_held_author
from permapress_api.auto_publish.services import republished_item_keys
from permapress_api.auto_publish.services import retry_run
from permapress_api.auto_publish.services import run_to_dict
from permapress_api.auto_publish.services import set_author_entries
from permapress_api.auto_publish.services import validate_mapping_document
from permapress_api.auto_publish.site_migration.control import pause_on_pipeline
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.ticker import migrated_urls
from permapress_api.auto_publish.support import Actor
from permapress_api.auto_publish.support import InvalidSupportAccessError
from permapress_api.auto_publish.support import pipeline_snapshot
from permapress_api.auto_publish.support import record_support_change
from permapress_api.auto_publish.support import record_support_retry
from permapress_api.auto_publish.support import record_support_update_publish
from permapress_api.auto_publish.support import support_access_for
from permapress_api.auto_publish.support import support_access_to_dict
from permapress_api.auto_publish.support import update_support_access
from permapress_api.auto_publish.support_requests import mark_seen
from permapress_api.auto_publish.support_requests import open_request_for
from permapress_api.auto_publish.support_requests import report
from permapress_api.auto_publish.support_requests import request_to_owner_dict
from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.billing.services import customer_email
from permapress_api.chain_rpc import ChainUnavailableError
from permapress_api.features import feature_on
from permapress_api.throttles import AddressThrottle
from permapress_api.throttles import LimitedAPIView
from permapress_api.throttles import RemoteReadThrottle
from permapress_api.throttles import WalletThrottle
from permapress_api.users.models import User

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import datetime

    from rest_framework.request import Request

logger = logging.getLogger(__name__)

# The SPA refuses links over 255 characters (Text's default limit).
# This only bounds the probe.
PORTFOLIO_URL_MAX = 2048
PUBLICATION_NAME_MAX = 256
PIPELINE_CREATE_KEY_MAX = 128
# How long Turn on's link check waits for its turn at the site.
LINK_WAIT_S = 10


def _support_switch(actor: Actor, field: str) -> bool:
    access = support_access_for(actor.wallet)
    return bool(access and access.enabled and getattr(access, field))


def _support_publish_refusal(actor: Actor) -> Response | None:
    """Try again publishes under the owner's name: Turn on's trust and grant (0250)."""
    if not actor.is_support:
        return None
    if not _support_switch(actor, "can_turn_on"):
        return support_refused("support_publish_off")
    if not is_grant_active(get_grant_for_wallet(actor.wallet)):
        return support_refused("grant_inactive")
    return None


def _support_put_refusal(
    actor: Actor,
    pipeline: FeedPipeline,
    fields: dict[str, Any],
) -> Response | None:
    """
    A support write to an existing pipeline (0219, 0224). On a running feed only Turn
    off is allowed; off → on needs Turn on and the owner's active grant.
    """
    if pipeline.enabled:
        return support_refused("support_feed_is_on") if fields["enabled"] else None
    if fields["enabled"]:
        if not _support_switch(actor, "can_turn_on"):
            return support_refused("support_turn_on_off")
        if not is_grant_active(get_grant_for_wallet(actor.wallet)):
            return support_refused("grant_inactive")
    # Publish an update starts publishing under the owner's name without them: Turn
    # on's trust. Ask me and Leave it publish less, so Support access is enough (0269).
    if (
        fields["on_item_change"] == ON_CHANGE_PUBLISH
        and pipeline.on_item_change != ON_CHANGE_PUBLISH
        and not _support_switch(actor, "can_turn_on")
    ):
        return support_refused("support_updates_off")
    return None


def _require_premium(wallet: str) -> Response | None:
    if not wallet_is_premium(wallet):
        return Response(
            {"error": "Premium required"},
            status=status.HTTP_403_FORBIDDEN,
        )
    return None


def _valid_mapping_document(raw: Any) -> dict[str, Any] | None:
    return validate_mapping_document(raw)


def _parse_pipeline_id(raw: str) -> int | None:
    if not raw or not raw.isdigit():
        return None
    value = int(raw)
    return value if value > 0 else None


def _owned_pipeline(
    wallet: str,
    pipeline_id: str,
) -> tuple[FeedPipeline | None, Response | None]:
    parsed = _parse_pipeline_id(pipeline_id)
    if parsed is None:
        return None, Response(
            {"error": "Not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    try:
        # Another chain's pipeline is not found here, not forbidden (0156).
        pipeline = FeedPipeline.objects.on_this_chain().get(pk=parsed)
    except FeedPipeline.DoesNotExist:
        return None, Response(
            {"error": "Not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    if pipeline.wallet_address != wallet:
        return None, Response(
            {"error": "Forbidden"},
            status=status.HTTP_403_FORBIDDEN,
        )
    return pipeline, None


def _feed_url(data: dict[str, Any], *, enabled: bool) -> tuple[str, Response | None]:
    """The feed address. Blank only while off: a Re-publish of a site with no feed
    keeps its map on a pipeline with no feed address."""
    feed_url = data.get("feedUrl")
    if not isinstance(feed_url, str):
        return "", Response(
            {"error": "Missing feedUrl"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if enabled and not feed_url.strip():
        return "", Response(
            {"error": "Add a feed address to turn Auto-publish on."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return feed_url, None


def _write_fields(  # noqa: PLR0911
    request: Request,
    stored_unassigned: str = "",
) -> tuple[dict[str, Any] | None, Response | None]:
    data = request.data if isinstance(request.data, dict) else {}
    enabled = data.get("enabled", False)
    mapping_raw = data.get("mappingDocument")
    if not isinstance(enabled, bool):
        # bool("false") is True, which would turn the feed on.
        return None, Response(
            {"error": "enabled must be true or false"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    feed_url, feed_err = _feed_url(data, enabled=enabled)
    if feed_err:
        return None, feed_err
    mapping_document = _valid_mapping_document(mapping_raw)
    if mapping_document is None:
        return None, Response(
            {"error": "Invalid mappingDocument"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # An absent publishWhen is None: create stores empty, update keeps what is stored.
    # A PUT that omits it must not clear the author's When (pausing once did).
    publish_raw = data.get("publishWhen")
    try:
        if "publishWhen" not in data:
            publish_when = None
        elif publish_raw in (None, ""):
            publish_when = empty_publish_when()
        else:
            publish_when = parse_publish_when(publish_raw)
    except InvalidPublishWhenError as exc:
        return None, Response(
            {"error": str(exc)},
            status=status.HTTP_400_BAD_REQUEST,
        )
    # Like publishWhen, an absent unassignedAuthor leaves the stored choice alone.
    unassigned, unassigned_err = parse_unassigned_author(
        data,
        stored_unassigned,
    )
    if unassigned_err:
        return None, Response(
            {"error": unassigned_err},
            status=status.HTTP_400_BAD_REQUEST,
        )
    publication_name, name_err = _publication_name(data)
    if name_err:
        return None, name_err
    # Absent: create uses the default, update keeps what is stored (0269). Where the
    # feature is dark it is ignored, as any field this API doesn't know.
    on_item_change = data.get("onItemChange") if feature_on(UPDATES_FLAG) else None
    if on_item_change is not None and on_item_change not in ON_CHANGE_CHOICES:
        return None, Response(
            {"error": "onItemChange must be publish, ask or leave."},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return {
        "on_item_change": on_item_change,
        "feed_url": feed_url.strip(),
        "mapping_document": mapping_document,
        "publish_when": publish_when,
        "unassigned": unassigned,
        "publication_name": publication_name,
        "enabled": enabled,
    }, None


def _publication_name(data: dict[str, Any]) -> tuple[str | None, Response | None]:
    """Display only, for email (0222). None when absent: keep the stored name."""
    if "publicationName" not in data:
        return None, None
    raw = data.get("publicationName")
    if raw is None:
        return "", None
    if not isinstance(raw, str):
        return None, Response(
            {"error": "publicationName must be a string"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return raw.strip()[:PUBLICATION_NAME_MAX], None


def _create_key(data: dict[str, Any]) -> tuple[str, Response | None]:
    """The client's name for this create. Blank: every POST creates."""
    raw = data.get("createKey")
    if raw in (None, ""):
        return "", None
    if not isinstance(raw, str) or len(raw.strip()) > PIPELINE_CREATE_KEY_MAX:
        return "", Response(
            {"error": "Invalid createKey"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    return raw.strip(), None


def _or_stored(value: str | None, stored: str) -> str:
    return stored if value is None else value


def _read_or_refuse[T](
    feed_url: str,
    read: Callable[[], list[T]],
    why: str,
) -> tuple[list[T] | None, Response | None]:
    """What `read` finds in the feed, or a 502 saying why it was needed."""
    try:
        return read(), None
    except Exception as exc:  # noqa: BLE001
        logger.info("Reading %s for a save failed: %s", feed_url, exc)
        return None, Response(
            {"error": f"Couldn't read the feed: {why_unreadable(exc)}. {why}"},
            status=status.HTTP_502_BAD_GATEWAY,
        )


def _baseline_or_refuse(
    feed_url: str,
) -> tuple[list[dict[str, Any]] | None, Response | None]:
    """
    Read the feed before turning on (0149). Without the list of items already
    there, the first poll would seal all of them, so a feed that can't be read
    is not turned on. The items also set each published item's baseline (0269).
    """
    return _read_or_refuse(
        feed_url,
        lambda: feed_items(feed_url),
        "Turning on needs to see which items are already there, so it stayed off.",
    )


def _republished_or_refuse(
    pipeline: FeedPipeline,
) -> tuple[list[str] | None, Response | None]:
    """
    Before a running feed leaves its publication: the items in it that a Re-publish
    through another feed holds. The poll finds those Re-publishes by publication, so
    after the change it would publish their posts again. Reads nothing without one.
    """
    migrated = migrated_urls(pipeline, through_others=True)
    if not migrated:
        return [], None
    return _read_or_refuse(
        pipeline.feed_url,
        lambda: republished_item_keys(pipeline.feed_url, migrated),
        "Changing the publication needs to see which posts a Re-publish already has, "
        "so nothing was saved.",
    )


STAYED_OFF = "It stayed off."
NOTHING_SAVED = "Nothing was saved."


def _link_required_from(wallet: str, now: datetime) -> datetime | None:
    """A feed just turned on needs the link from now. Where the flag is off nothing
    checked it, so it stays undated and gets the 30 days once the flag is on."""
    return now if feature_on(feed_links.FLAG, wallet) else None


def _link_or_refuse(
    wallet: str,
    publication: str,
    feed_url: str,
    fallout: str,
) -> Response | None:
    """
    A feed turns on, or changes while on, only while its site links back (permapress
    0345). Checked now, whatever the last answer was, and before the feed is read for
    its baseline. Support is checked like the owner.
    """
    if not feature_on(feed_links.FLAG, wallet):
        return None
    link = feed_links.link_for(wallet, publication, feed_url)
    try:
        result = feed_links.check(
            link,
            Fetcher(budget_s=REQUEST_BUDGET_S, wait_s=LINK_WAIT_S),
        )
    except ChainUnavailableError:
        return Response(
            {
                "error": f"Couldn't read the chain to check the link. {fallout}",
                "code": "link_unchecked",
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    if result.passed:
        return None
    site = feed_links.label(link)
    if result.failed:
        return Response(
            {
                "error": f"Couldn't read {site} to check its link. {fallout}",
                "code": "link_unchecked",
            },
            status=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
    return Response(
        {
            "error": f"Link {site} to your PermaPress page first.",
            "code": "link_missing",
        },
        status=status.HTTP_409_CONFLICT,
    )


def _items_to_skip(  # noqa: PLR0911
    pipeline: FeedPipeline,
    fields: dict[str, Any],
    requested: str,
) -> tuple[list[str] | None, list[dict[str, Any]] | None, Response | None]:
    """The pipeline's ``baseline_item_keys`` after this save, the feed's items when it
    starts a new baseline (0269), or the refusal. Turning on, or moving to another feed
    or publication while on, needs the link back (0345).
    """
    stored = pipeline.baseline_item_keys or []
    if not fields["enabled"]:
        return stored, None, None
    new_feed = not pipeline.enabled or fields["feed_url"] != pipeline.feed_url
    if not new_feed and requested in ("", pipeline.publication_seed_uid):
        return stored, None, None
    refused = _link_or_refuse(
        pipeline.wallet_address,
        requested or pipeline.publication_seed_uid,
        fields["feed_url"],
        NOTHING_SAVED if pipeline.enabled else STAYED_OFF,
    )
    if refused:
        return None, None, refused
    # Off → on, or a new feed while on: what is in the feed now is not new.
    if new_feed:
        items, refused = _baseline_or_refuse(fields["feed_url"])
        if items is None:
            return None, None, refused
        return [item_key_for(item) for item in items], items, None
    keys, refused = _republished_or_refuse(pipeline)
    if keys is None:
        return None, None, refused
    return list(dict.fromkeys([*stored, *keys])), None, None


def _lock_publication(
    pipeline: FeedPipeline,
    requested: str,
) -> tuple[str, Response | None]:
    """The publication a save writes, under the pipeline's row lock, or the refusal.

    An unfinished Re-publish publishes to the pipeline's publication, and the owner's
    approval names it, so it can't change. Starting and approving a Re-publish take the
    same lock, so neither lands between this check and the save. ``no_key`` lets the
    ticker insert a run, holding the Re-publish's lock, without waiting for this one.
    A save that names no publication keeps the row's, which may be newer than
    ``pipeline``'s.
    """
    locked = (
        FeedPipeline.objects.select_for_update(no_key=True)
        .filter(pk=pipeline.pk)
        .first()
    )
    if locked is None:
        return "", Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
    if not requested or requested == locked.publication_seed_uid:
        return locked.publication_seed_uid, None
    if Migration.objects.filter(pipeline=locked).unfinished().exists():
        return "", Response(
            {
                "error": (
                    "A Re-publish is using this feed, so the feed's publication "
                    "can't change. Cancel the Re-publish or let it finish first."
                ),
            },
            status=status.HTTP_409_CONFLICT,
        )
    return requested, None


class FeedPipelineListView(OwnerOrSupportAPIView):
    """List or create feed pipelines owned by the JWT wallet."""

    def get(self, request: Request) -> Response:
        actor = self.actor
        wallet = actor.wallet
        pipelines = (
            FeedPipeline.objects.on_this_chain()
            .filter(
                wallet_address=wallet,
            )
            .order_by(
                "-connected_at",
                "-last_polled_at",
            )
        )
        return Response({"pipelines": [pipeline_to_dict(p) for p in pipelines]})

    def post(self, request: Request) -> Response:  # noqa: C901, PLR0911, PLR0912
        actor = self.actor
        wallet = actor.wallet
        premium_err = _require_premium(wallet)
        if premium_err:
            return premium_err
        if actor.is_support and not _support_switch(actor, "can_create"):
            return support_refused("support_create_off")

        data = request.data if isinstance(request.data, dict) else {}
        publication_seed_uid = data.get("publicationSeedUid")
        if (
            not isinstance(publication_seed_uid, str)
            or not publication_seed_uid.strip()
        ):
            return Response(
                {"error": "Missing publicationSeedUid"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        fields, fields_err = _write_fields(request)
        if fields_err:
            return fields_err
        assert fields is not None
        create_key, key_err = _create_key(data)
        if key_err:
            return key_err
        # A repeat changes nothing: the row keeps the baseline it was made with (0149),
        # and the feed is not read again. 200 tells the client no row was made.
        if create_key:
            existing = (
                FeedPipeline.objects.on_this_chain()
                .filter(wallet_address=wallet, create_key=create_key)
                .first()
            )
            if existing:
                return Response(pipeline_to_dict(existing))
        if actor.is_support:
            # Support creates a pipeline off, whatever the body says (0219).
            fields["enabled"] = False
        baseline: list[str] = []
        if fields["enabled"]:
            link_err = _link_or_refuse(
                wallet,
                publication_seed_uid,
                fields["feed_url"],
                STAYED_OFF,
            )
            if link_err:
                return link_err
            items, baseline_err = _baseline_or_refuse(fields["feed_url"])
            if baseline_err:
                return baseline_err
            assert items is not None
            baseline = [item_key_for(item) for item in items]
        now = timezone.now()
        values = {
            "publication_seed_uid": publication_seed_uid.strip(),
            "publication_name": fields["publication_name"] or "",
            "feed_url": fields["feed_url"],
            "mapping_document": fields["mapping_document"],
            "mapping_updated_at": now,
            "publish_when": (
                fields["publish_when"]
                if fields["publish_when"] is not None
                else empty_publish_when()
            ),
            "enabled": fields["enabled"],
            "connected_at": now if fields["enabled"] else None,
            "link_required_from": (
                _link_required_from(wallet, now) if fields["enabled"] else None
            ),
            "baseline_item_keys": baseline,
            **(fields["unassigned"] or {}),
            "on_item_change": fields["on_item_change"] or new_feed_on_change(),
        }
        if not create_key:
            pipeline = FeedPipeline.objects.create(wallet_address=wallet, **values)
        else:
            # A repeat can pass the check above while the first is reading the feed.
            # The constraint picks one; the other's baseline is dropped with its row.
            pipeline, created = FeedPipeline.objects.on_this_chain().get_or_create(
                wallet_address=wallet,
                create_key=create_key,
                defaults=values,
            )
            if not created:
                return Response(pipeline_to_dict(pipeline))
        record_support_change(pipeline, actor, before=None)
        return Response(pipeline_to_dict(pipeline), status=status.HTTP_201_CREATED)


def _set_unassigned_author(
    pipeline: FeedPipeline,
    unassigned: dict[str, str] | None,
) -> None:
    """Apply the 0184 choice from a write. Leaving Hold releases nothing (0248)."""
    for key, value in (unassigned or {}).items():
        setattr(pipeline, key, value)


class FeedPipelineDetailView(OwnerOrSupportAPIView):
    # Deleting is the owner's alone (0219): support's token is refused there.
    owner_only_methods = ("DELETE",)

    def get(self, request: Request, pipeline_id: str) -> Response:
        actor = self.actor
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        return Response(pipeline_to_dict(pipeline))

    def put(self, request: Request, pipeline_id: str) -> Response:  # noqa: C901, PLR0911, PLR0912, PLR0915
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err

        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None

        fields, fields_err = _write_fields(request, pipeline.unassigned_author)
        if fields_err:
            return fields_err
        assert fields is not None

        before = pipeline_snapshot(pipeline)
        if actor.is_support:
            refused = _support_put_refusal(actor, pipeline, fields)
            if refused:
                return refused
            if pipeline.enabled:
                # Turn off, and nothing else: a running feed is read-only to support
                # in the first release (0224), so the rest of the body is ignored.
                pipeline.enabled = False
                pipeline.save(update_fields=["enabled"])
                record_support_change(pipeline, actor, before=before)
                return Response(pipeline_to_dict(pipeline))

        publication_seed_uid = (
            request.data.get("publicationSeedUid")
            if isinstance(request.data, dict)
            else None
        )
        requested = (
            publication_seed_uid.strip()
            if isinstance(publication_seed_uid, str)
            else ""
        )
        pipeline.publication_name = _or_stored(
            fields["publication_name"],
            pipeline.publication_name,
        )

        turning_on = fields["enabled"] and not pipeline.enabled
        skipped, in_feed, skipped_err = _items_to_skip(pipeline, fields, requested)
        if skipped_err:
            return skipped_err
        assert skipped is not None
        pipeline.baseline_item_keys = skipped

        now = timezone.now()
        map_edit = mapping_changed(
            pipeline.mapping_document,
            fields["mapping_document"],
        )
        pipeline.feed_url = fields["feed_url"]
        pipeline.mapping_document = fields["mapping_document"]
        if map_edit:
            pipeline.mapping_updated_at = now
        if fields["publish_when"] is not None:
            pipeline.publish_when = fields["publish_when"]
        _set_unassigned_author(pipeline, fields["unassigned"])
        if fields["on_item_change"]:
            pipeline.on_item_change = fields["on_item_change"]
        # "On since" is when it was turned on, not when it was last written.
        # Turning on also clears why the server last turned it off (0222).
        if turning_on:
            pipeline.connected_at = now
            pipeline.link_required_from = _link_required_from(
                pipeline.wallet_address,
                now,
            )
            pipeline.off_reason = ""
            pipeline.turned_off_at = None
        pipeline.enabled = fields["enabled"]
        pipeline.last_error = ""
        with transaction.atomic():
            # After the feed is read, so the lock isn't held through a slow site.
            publication, refused = _lock_publication(pipeline, requested)
            if refused:
                return refused
            pipeline.publication_seed_uid = publication
            if not turning_on:
                # The poll may have dated it since this request read the row (0345).
                pipeline.refresh_from_db(fields=["link_required_from"])
            pipeline.save()
            if in_feed is not None:
                record_turn_on_baseline(pipeline, in_feed)
            if map_edit:
                # Posts already started finish under the map they were mapped with;
                # resume needs a test of the new one.
                pause_on_pipeline(pipeline, Migration.PausedReason.MAP_CHANGED)
        record_support_change(pipeline, actor, before=before)
        return Response(pipeline_to_dict(pipeline))

    def delete(self, request: Request, pipeline_id: str) -> Response:
        # The owner's alone (0219), with or without Premium: what they made is theirs
        # to remove after a subscription ends (0263).
        wallet = self.actor.wallet
        pipeline, pipe_err = _owned_pipeline(wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        with transaction.atomic():
            locked = (
                FeedPipeline.objects.select_for_update().filter(pk=pipeline.pk).first()
            )
            if locked is None:
                return Response(
                    {"error": "Not found"},
                    status=status.HTTP_404_NOT_FOUND,
                )
            if has_run_in_flight(locked):
                return Response(
                    {"error": "A post is publishing. Try again when it finishes."},
                    status=status.HTTP_409_CONFLICT,
                )
            migrations = Migration.objects.filter(pipeline=locked)
            if migrations.unfinished().exists():
                return Response(
                    {"error": "A Re-publish is using this feed. Cancel it first."},
                    status=status.HTTP_409_CONFLICT,
                )
            migrations.update(pipeline=None)
            locked.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class FeedPipelineAuthorsView(OwnerOrSupportAPIView):
    """Write the authors lookup entries alone; never pauses (0185)."""

    def put(self, request: Request, pipeline_id: str) -> Response:
        # Support may assign names on a running feed: this never pauses (0185, 0224).
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        data = request.data if isinstance(request.data, dict) else {}
        before = pipeline_snapshot(pipeline)
        try:
            set_author_entries(pipeline, data.get("entries"))
        except AuthorsRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        record_support_change(pipeline, actor, before=before)
        return Response({"pipeline": pipeline_to_dict(pipeline)})


class FeedPipelineTestView(OwnerOrSupportAPIView):
    """Dry-run map + resolve for one sample item (0118). Does not seal.

    One budget covers the feed and every page and file the map reads.
    """

    def post(self, request: Request, pipeline_id: str) -> Response:
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err

        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None

        data = request.data if isinstance(request.data, dict) else {}
        raw_index = data.get("itemIndex", 0)
        if isinstance(raw_index, bool) or not isinstance(raw_index, (int, float)):
            return Response(
                {"error": "itemIndex must be a number"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        item_index = int(raw_index)
        fetcher = Fetcher(budget_s=REQUEST_BUDGET_S)
        try:
            if "testId" in data:
                return self._one_of_several(pipeline, data, item_index, fetcher)
            return self._one(pipeline, data, item_index, fetcher)
        except OverBudgetError as exc:
            site = urlsplit(exc.url).hostname or "the feed"
            return Response(
                {
                    "error": f"PermaPress couldn't read {site} just now. "
                    "Try again in a minute.",
                },
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

    @staticmethod
    def _one(
        pipeline: FeedPipeline,
        data: dict[str, Any],
        item_index: int,
        fetcher: Fetcher,
    ) -> Response:
        """One item, kept as a Tested run."""
        feed_url_raw = data.get("feedUrl")
        feed_url: str | None = None
        if isinstance(feed_url_raw, str) and feed_url_raw.strip():
            feed_url = feed_url_raw.strip()

        run, assessment = dry_run_pipeline_item(
            pipeline,
            fetcher=fetcher,
            item_index=item_index,
            feed_url=feed_url,
        )
        outcome = outcome_fields(assessment)
        if run is None:
            return Response({"skipped": True, "message": None, **outcome})
        return Response(
            {
                "run": run_to_dict(run),
                "bag": assessment.bag,
                "skipped": False,
                # Non-empty means ingest would hold this item, not seal it.
                "missing": list(assessment.missing),
                "message": None,
                # An item already published: what changed and what the saved
                # setting would do with it (0269). Null for an item not published.
                "update": update_preview(pipeline, run.raw_item),
                **outcome,
            },
        )

    def _one_of_several(
        self,
        pipeline: FeedPipeline,
        data: dict[str, Any],
        item_index: int,
        fetcher: Fetcher,
    ) -> Response:
        """One item of a test over several. Writes no run: the runs list is for items
        that arrived. An item past the budget fails alone, so the others still get
        their answers."""
        try:
            test_id = uuid.UUID(data["testId"])
        except AttributeError, TypeError, ValueError:
            return Response(
                {"error": "testId must be a UUID"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not pipeline.feed_url.strip():
            return Response(
                {"error": "This Auto-publish has no feed."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            xml = feed_xml_for_test(pipeline, test_id, fetcher)
            items = fetcher.within_budget(
                pipeline.feed_url,
                lambda t: parse_feed_xml(xml, timeout=t),
            )
        except FetchRefusedError as exc:
            return Response(
                {"error": f"Failed to fetch feed: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except (httpx.HTTPError, TypeError) as exc:
            return Response(
                {"error": f"Failed to fetch feed: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )
        wanted = data.get("item")
        raw_item = find_item(
            items,
            wanted if isinstance(wanted, dict) else None,
            item_index,
        )
        if raw_item is None:
            assessment = failed(ITEM_GONE)
        else:
            assessment = assess_feed_item(
                pipeline,
                raw_item,
                fetcher=fetcher,
                out_of_time=ITEM_OUT_OF_TIME,
            )
        bag = assessment.bag
        if raw_item is not None and bag is not None:
            bag = bag_with_file_addresses(pipeline, raw_item, bag)
        return Response(
            {
                **outcome_fields(assessment),
                "heldAuthor": assessment.held_author or None,
                "newStandIns": list(assessment.new_stand_ins),
                "bag": bag,
                "missing": list(assessment.missing),
            },
        )


class FeedPreviewView(OwnerOrSupportAPIView):
    def post(self, request: Request) -> Response:
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err

        feed_url = (
            request.data.get("feedUrl") if isinstance(request.data, dict) else None
        )
        if not isinstance(feed_url, str) or not feed_url.strip():
            return Response(
                {"error": "Missing feedUrl"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            xml = fetch_feed_xml(feed_url.strip())
        except FetchRefusedError as exc:
            return Response(
                {"error": f"Failed to fetch feed: {exc}"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        except httpx.HTTPError as exc:
            return Response(
                {"error": f"Failed to fetch feed: {exc}"},
                status=status.HTTP_502_BAD_GATEWAY,
            )

        channel_title = None
        lower = xml.lower()
        start = lower.find("<title")
        if start != -1:
            gt = xml.find(">", start)
            end = xml.find("</title>", gt) if gt != -1 else -1
            if gt != -1 and end != -1:
                channel_title = xml[gt + 1 : end].strip()[:256] or None

        return Response({"xml": xml, "channelTitle": channel_title})


def _media_preview(content_type: str, data: bytes) -> dict[str, str]:
    """The sample's preview fields, or none for a type resolve-media doesn't serve.

    Such a file still maps, so it isn't an ``error``: the app drops a file with one from
    the map's sources.
    """
    stored = store_media_blob(content_type=content_type, data=data)
    if stored is None:
        return {}
    return {
        "contentType": stored.content_type,
        "mediaProxyUrl": f"/api/auto-publish/resolve-media/{stored.token}",
    }


UNKNOWN_URL = "Could not tell what this URL is."


class FeedResolveView(OwnerOrSupportAPIView):
    """Probe a URL for the feed map sample (0113)."""

    def post(self, request: Request) -> Response:  # noqa: C901, PLR0911
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err

        page_url = request.data.get("url") if isinstance(request.data, dict) else None
        if not isinstance(page_url, str) or not page_url.strip():
            return Response(
                {"error": "Missing url"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        url = page_url.strip()

        try:
            classified = classify_url(url)
        except (httpx.HTTPError, TypeError, ValueError) as exc:
            logger.info("resolve classify failed for %s: %s", url, exc)
            return Response(
                {
                    "class": "unknown",
                    "contentType": "",
                    "error": UNKNOWN_URL,
                },
            )

        media_class = classified.get("class")
        content_type = (
            classified.get("contentType")
            if isinstance(classified.get("contentType"), str)
            else ""
        )
        probe_error = (
            classified.get("error")
            if isinstance(classified.get("error"), str)
            else None
        )

        body: dict[str, Any] = {
            "class": media_class if isinstance(media_class, str) else "unknown",
            "contentType": content_type,
        }
        if probe_error:
            body["error"] = probe_error

        if body["class"] == "html":
            try:
                extracted = extract_article(url)
                html = extracted.get("html")
                if isinstance(html, str) and html.strip():
                    body["extractHtml"] = html
                else:
                    body["error"] = "Could not extract this URL."
            except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
                logger.info("resolve extract failed for %s: %s", url, exc)
                body["error"] = "Could not extract this URL."
            return Response(body)

        if body["class"] in ("image", "audio", "video"):
            try:
                fetched = fetch_remote_file(url)
                b64 = fetched.get("base64")
                ct = fetched.get("contentType")
                if not isinstance(b64, str) or not isinstance(ct, str):
                    body["error"] = "Could not fetch this file."
                    return Response(body)
                raw = base64.b64decode(b64)
                body.update(_media_preview(ct, raw))
            except (httpx.HTTPError, TypeError, ValueError, RuntimeError) as exc:
                logger.info("resolve fetch-file failed for %s: %s", url, exc)
                body["error"] = "Could not fetch this file."
            return Response(body)

        if body["class"] == "unknown" and not body.get("error"):
            body["error"] = UNKNOWN_URL
        return Response(body)


class PortfolioWalletThrottle(WalletThrottle):
    scope = "portfolio"
    rate_setting = "PORTFOLIO_THROTTLE_RATE"


class PortfolioIPThrottle(AddressThrottle):
    scope = "portfolio_ip"
    rate_setting = "PORTFOLIO_IP_THROTTLE_RATE"


class PortfolioResolveView(LimitedAPIView, WalletAPIView):
    """Probe a link for a portfolio clip (0197). Signed in; no premium gate.

    Body: ``url``, and optionally ``maxFileBytes``: a file over it is reported by size
    and not kept. The media it returns is served by ``FeedResolveMediaView`` for ten
    minutes.
    """

    throttle_classes = [
        PortfolioWalletThrottle,
        PortfolioIPThrottle,
        RemoteReadThrottle,
    ]

    def post(self, request: Request) -> Response:
        data = request.data if isinstance(request.data, dict) else {}
        page_url = data.get("url")
        if not isinstance(page_url, str) or not page_url.strip():
            return Response(
                {"error": "Missing url"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        url = page_url.strip()
        is_link = re.match(r"^https?://", url, re.IGNORECASE) is not None
        if not is_link or len(url) > PORTFOLIO_URL_MAX:
            return Response(
                {"error": "Not an http(s) link"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        raw_max = data.get("maxFileBytes")
        max_bytes: int | None = None
        if isinstance(raw_max, int) and not isinstance(raw_max, bool) and raw_max > 0:
            max_bytes = raw_max

        return self._respond(url, max_bytes)

    def _respond(self, url: str, max_bytes: int | None) -> Response:
        return Response(resolve_portfolio_url(url, max_bytes=max_bytes))


class PortfolioImagesView(PortfolioResolveView):
    """The images a clip's page offers, for *Change image* (0266). Signed in; no
    premium gate.

    Same body as ``PortfolioResolveView``: ``url``, and optionally ``maxFileBytes``,
    over which an image isn't offered. The images are served by
    ``FeedResolveMediaView`` for ten minutes.
    """

    def _respond(self, url: str, max_bytes: int | None) -> Response:
        return Response(portfolio_image_candidates(url, max_bytes=max_bytes))


class FetchTextWalletThrottle(WalletThrottle):
    scope = "fetch_text"
    rate_setting = "FETCH_TEXT_THROTTLE_RATE"


class FetchTextIPThrottle(AddressThrottle):
    scope = "fetch_text_ip"
    rate_setting = "FETCH_TEXT_IP_THROTTLE_RATE"


class FetchTextView(LimitedAPIView, WalletAPIView):
    """A page's HTML for Bring-in on the web app (desktop fetches it itself).

    ``GET ?url=``. Signed in with the billing JWT, which any wallet gets by signing
    in; no premium gate (0235). The fetch connects only to public addresses
    (``fetch_text``); this view bounds the URL.
    """

    throttle_classes = [
        FetchTextWalletThrottle,
        FetchTextIPThrottle,
        RemoteReadThrottle,
    ]

    def get(self, request: Request) -> HttpResponse | Response:
        raw = request.query_params.get("url", "").strip()
        if not raw:
            return Response(
                {"error": "Missing url query parameter"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        is_link = re.match(r"^https?://", raw, re.IGNORECASE) is not None
        if not is_link or len(raw) > PORTFOLIO_URL_MAX:
            return Response(
                {"error": "Only http(s) URLs are allowed"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            text = fetch_text(raw)
        except FetchTextError as exc:
            body: dict[str, Any] = {"error": str(exc)}
            if exc.upstream_status is not None:
                body["upstreamStatus"] = exc.upstream_status
            return Response(body, status=exc.status)
        return HttpResponse(
            text,
            content_type="text/plain; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )


class FeedResolveMediaView(PublicAPIView):
    """Short-lived sample media for Preview file (0113).

    Auth is the opaque token — browsers cannot send Bearer on <img>/<audio> src.
    Only the types in ``media_cache.SERVED_MEDIA_TYPES`` are served; any other is a 404.
    """

    def get(self, request: Request, token: str) -> HttpResponse:
        blob = load_media_blob(token)
        if blob is None:
            return HttpResponse(status=404)
        return HttpResponse(
            blob["data"],
            content_type=blob["contentType"],
            headers={
                "Cache-Control": "private, max-age=60",
                "Content-Security-Policy": "default-src 'none'; sandbox",
                "X-Content-Type-Options": "nosniff",
            },
        )


class FeedRunsView(OwnerOrSupportAPIView):
    def get(self, request: Request, pipeline_id: str) -> Response:
        actor = self.actor
        wallet = actor.wallet
        parsed = _parse_pipeline_id(pipeline_id)
        if parsed is None:
            return Response({"runs": []})
        try:
            pipeline = FeedPipeline.objects.on_this_chain().get(pk=parsed)
        except FeedPipeline.DoesNotExist:
            return Response({"runs": []})
        if pipeline.wallet_address != wallet:
            return Response(
                {"error": "Forbidden"},
                status=status.HTTP_403_FORBIDDEN,
            )
        runs = FeedItemRun.objects.filter(pipeline=pipeline)[:50]
        return Response({"runs": [run_to_dict(r) for r in runs]})


class FeedRunRetryView(OwnerOrSupportAPIView):
    """Try a held or failed item again with the current map and When (0147)."""

    def post(self, request: Request, pipeline_id: str, run_id: str) -> Response:  # noqa: PLR0911
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        refusal = _support_publish_refusal(actor)
        if refusal:
            return refusal
        parsed_run = _parse_pipeline_id(run_id)
        try:
            run = FeedItemRun.objects.select_related("pipeline").get(
                pk=parsed_run,
                pipeline=pipeline,
            )
        except FeedItemRun.DoesNotExist:
            return Response(
                {"error": "Run not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        if actor.is_support and run.migration_id:
            # Try again publishes the author's archive under their name: theirs alone.
            return Response(
                {
                    "error": "Support can't try a Re-publish post again.",
                    "code": "support_republish",
                },
                status=status.HTTP_403_FORBIDDEN,
            )
        try:
            run = retry_run(run)
        except RetryRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        record_support_retry(pipeline, actor, [run])
        return Response({"run": run_to_dict(run)})


class FeedRunCancelView(WalletAPIView):
    """Take a queued item out of the publish queue before it starts (0248)."""

    def post(self, request: Request, pipeline_id: str, run_id: str) -> Response:
        # No Premium check: taking an item out of the queue publishes nothing.
        wallet = self.wallet
        pipeline, pipe_err = _owned_pipeline(wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        try:
            run = FeedItemRun.objects.get(
                pk=_parse_pipeline_id(run_id),
                pipeline=pipeline,
            )
        except FeedItemRun.DoesNotExist:
            return Response(
                {"error": "Run not found"},
                status=status.HTTP_404_NOT_FOUND,
            )
        try:
            run = cancel_run(run)
        except RetryRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({"run": run_to_dict(run)})


class FeedPipelineReleaseView(OwnerOrSupportAPIView):
    """Publish every item held for one name, when the author asks (0248)."""

    def post(self, request: Request, pipeline_id: str) -> Response:  # noqa: PLR0911
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        refusal = _support_publish_refusal(actor)
        if refusal:
            return refusal
        data = request.data if isinstance(request.data, dict) else {}
        held_author = data.get("heldAuthor")
        if not isinstance(held_author, str) or not held_author.strip():
            return Response(
                {"error": "heldAuthor is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            runs = release_held_author(
                pipeline,
                held_author,
                include_migration_runs=not actor.is_support,
            )
        except SupportRepublishRefusedError as exc:
            return Response(
                {"error": str(exc), "code": "support_republish"},
                status=status.HTTP_403_FORBIDDEN,
            )
        except RetryRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        record_support_retry(pipeline, actor, runs)
        return Response({"runs": [run_to_dict(run) for run in runs]})


class FeedPipelineCheckView(WalletAPIView):
    """Check now: poll this pipeline's feed immediately, once per cooldown (0152)."""

    def post(self, request: Request, pipeline_id: str) -> Response:
        wallet = self.wallet
        premium_err = _require_premium(wallet)
        if premium_err:
            return premium_err
        pipeline, pipe_err = _owned_pipeline(wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        try:
            created = check_now(pipeline)
        except CheckRefusedError as exc:
            if exc.next_check_at is None:
                return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
            retry_after = max(
                1,
                int((exc.next_check_at - timezone.now()).total_seconds()),
            )
            return Response(
                {"error": str(exc), "nextCheckAt": exc.next_check_at.isoformat()},
                status=status.HTTP_429_TOO_MANY_REQUESTS,
                headers={"Retry-After": str(retry_after)},
            )
        pipeline.refresh_from_db()
        return Response({"pipeline": pipeline_to_dict(pipeline), "created": created})


class FeedAutomationStatusView(WalletAPIView):
    def get(self, request: Request) -> Response:
        wallet = self.wallet
        grant = get_grant_for_wallet(wallet)
        if grant is None:
            return Response({"status": "missing", "needsEnroll": True})
        return Response(grant_to_dict(grant))


class KeysToRemoveAPIView(WalletAPIView):
    """404 wherever the ``owner-removes-key`` flag is off, whoever asks (0301)."""

    def sign_in(self, request: Request) -> None:
        if not feature_on("owner-removes-key"):
            raise RefusedError(
                Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND),
            )
        super().sign_in(request)


class KeysToRemoveView(KeysToRemoveAPIView):
    """The owner's open keys to remove; a chain read first closes gone ones (0301)."""

    def get(self, request: Request) -> Response:
        wallet = self.wallet
        keys = [removal_to_dict(r, checked=c) for r, c in refresh_open(wallet)]
        return Response({"keys": keys})


class KeyToRemoveCheckView(KeysToRemoveAPIView):
    """After the owner's wallet step: close the record if the chain shows it gone."""

    def post(self, request: Request, removal_id: int) -> Response:
        wallet = self.wallet
        removal = (
            SessionKeyRemoval.objects.on_this_chain()
            .filter(
                pk=removal_id,
                wallet_address=wallet.strip().lower(),
                closed_at__isnull=True,
            )
            .first()
        )
        if removal is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        try:
            closed = check_removal(removal)
        except ChainUnavailableError:
            return Response(
                {"error": "chain unavailable"},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response({"closed": closed})


EXECUTOR_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


PREPARE_SIGNER_ERROR = (
    "PermaPress couldn't create the key Auto-publish signs with, so nothing changed. "
    "Try again in a minute."
)


class FeedAutomationPrepareView(WalletAPIView):
    def post(self, request: Request) -> Response:
        wallet = self.wallet
        premium_err = _require_premium(wallet)
        if premium_err:
            return premium_err

        managed = (
            request.data.get("managedAddress")
            if isinstance(request.data, dict)
            else None
        )
        if not isinstance(managed, str) or not managed.strip().startswith("0x"):
            return Response(
                {"error": "Missing managedAddress"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        executor = (
            request.data.get("executorAddress")
            if isinstance(request.data, dict)
            else None
        )
        if executor is not None and not (
            isinstance(executor, str) and EXECUTOR_ADDRESS_RE.match(executor.strip())
        ):
            return Response(
                {"error": "Invalid executorAddress"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            grant = prepare_grant(
                wallet=wallet,
                managed_address=managed.strip(),
                executor_address=executor.strip() if executor else None,
            )
        except KeySignerError:
            # Raised before the grant row is touched, so trying again is safe.
            logger.exception("key signer: couldn't create a session key")
            return Response(
                {"error": PREPARE_SIGNER_ERROR},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        return Response(grant_to_dict(grant))


class FeedAutomationConfirmView(WalletAPIView):
    def post(self, request: Request) -> Response:
        wallet = self.wallet
        premium_err = _require_premium(wallet)
        if premium_err:
            return premium_err

        data = request.data if isinstance(request.data, dict) else {}
        session_key = data.get("sessionKeyAddress")
        auth_uid = data.get("authorizationUid")
        if not isinstance(session_key, str) or not isinstance(auth_uid, str):
            return Response(
                {"error": "Missing sessionKeyAddress or authorizationUid"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        try:
            grant = confirm_grant(
                wallet=wallet,
                session_key_address=session_key,
                authorization_uid=auth_uid,
            )
        except GrantRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        except LookupError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_404_NOT_FOUND)
        except ValueError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(grant_to_dict(grant))


class FeedAutomationRevokeView(WalletAPIView):
    def post(self, request: Request) -> Response:
        wallet = self.wallet
        # No Premium check: removing PermaPress's key is the owner's to do,
        # Premium or not (0219, 0222). A lapsed owner's grant stays enrolled
        # until they revoke it.

        grant = get_grant_for_wallet(wallet)
        if grant is None:
            return Response({"status": "missing", "needsEnroll": True})

        disable_pipelines = True
        if isinstance(request.data, dict) and "disablePipelines" in request.data:
            disable_pipelines = bool(request.data.get("disablePipelines"))

        if disable_pipelines:
            # The grant being revoked is this chain's; so are the pipelines it ran.
            FeedPipeline.objects.on_this_chain().filter(
                wallet_address=wallet.lower(),
            ).update(
                enabled=False,
            )

        revoked = revoke_grant_local(wallet=wallet)
        assert revoked is not None
        body = grant_to_dict(revoked)
        body["sessionKeyAddress"] = grant.session_key_address
        body["managedAddress"] = grant.managed_address
        body["authorizationUid"] = grant.authorization_uid or None
        return Response(body)


class SupportAccessView(WalletAPIView):
    """
    The owner's support access switches (0219). Billing JWT only: a support token
    never reads or changes them. A wallet that was never Premium has no row (404).
    """

    def get(self, request: Request) -> Response:
        wallet = self.wallet
        access = support_access_for(wallet)
        if access is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        return Response(support_access_to_dict(access))

    def put(self, request: Request) -> Response:
        wallet = self.wallet
        access = support_access_for(wallet)
        if access is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        data = request.data if isinstance(request.data, dict) else {}
        try:
            access = update_support_access(access, data)
        except InvalidSupportAccessError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(support_access_to_dict(access))


class SupportRequestCurrentView(WalletAPIView):
    """
    The wallet's open support request, as the owner reads it (0261), or null. Billing
    JWT only: support mode never sees or answers a request. Reading re-runs each
    action's check, so a request the owner already settled closes here.
    """

    def get(self, request: Request) -> Response:
        wallet = self.wallet
        open_request = open_request_for(wallet)
        body = request_to_owner_dict(open_request) if open_request else None
        return Response({"request": body})


def _owners_request(wallet: str, request_id: str) -> SupportRequest | None:
    parsed = _parse_pipeline_id(request_id)
    if parsed is None:
        return None
    return (
        SupportRequest.objects.on_this_chain()
        .filter(pk=parsed, wallet_address=wallet.lower())
        .first()
    )


class SupportRequestSeenView(WalletAPIView):
    """The owner's app opened the request (0261), for the admin's status."""

    def post(self, request: Request, request_id: str) -> Response:
        wallet = self.wallet
        support_request = _owners_request(wallet, request_id)
        if support_request is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        mark_seen(support_request)
        return Response({"seenAt": support_request.seen_at.isoformat()})


class SupportRequestReportView(WalletAPIView):
    """
    What the owner's press did with one action (0261). The answer is the server's
    check, not the report: `done` is true only when the server can see it.
    """

    def post(self, request: Request, request_id: str) -> Response:
        wallet = self.wallet
        support_request = _owners_request(wallet, request_id)
        if support_request is None:
            return Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND)
        data = request.data if isinstance(request.data, dict) else {}
        key = data.get("action")
        ok = data.get("ok")
        error = data.get("error", "")
        if key not in support_request.actions:
            return Response(
                {"error": "action isn't in this request"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if not isinstance(ok, bool) or not isinstance(error, str):
            return Response(
                {"error": "ok must be true or false, error a string"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        check = report(support_request, key, ok=ok, error=error)
        return Response(
            {"done": check.done, "requestDone": not support_request.is_open},
        )


class NotificationsView(WalletAPIView):
    """
    The owner's notification settings (0221): the address email goes to, and each
    switchable email. Billing JWT only. *Premium ended* and the notice to feeds that
    need a link (0345) are always sent, so they aren't preferences here.
    """

    def get(self, request: Request) -> Response:
        wallet = self.wallet
        return Response(
            {
                "address": customer_email(wallet),
                "preferences": preferences_to_dict(wallet),
            },
        )

    def put(self, request: Request) -> Response:
        wallet = self.wallet
        data = request.data if isinstance(request.data, dict) else {}
        for name, kind in (
            ("supportChanges", SUPPORT_CHANGES),
            ("supportRequests", SUPPORT_REQUESTS),
            ("republish", REPUBLISH),
            ("feedLink", FEED_LINK),
        ):
            if name not in data:
                continue
            value = data[name]
            if not isinstance(value, bool):
                return Response(
                    {"error": f"{name} must be true or false"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            set_preference(wallet, kind, enabled=value)
        return Response(
            {
                "address": customer_email(wallet),
                "preferences": preferences_to_dict(wallet),
            },
        )


class SupportSessionView(OwnerOrSupportAPIView):
    """
    What support mode needs to draw the owner's page (0219, 0224): whose it is, which
    verbs the owner allows, and whether Premium and the owner's grant are active. Read
    on every page load, so a switch the owner changes shows on staff's next load.
    Support tokens only.
    """

    def get(self, request: Request) -> Response:
        actor = self.actor
        if actor.staff_user_id is None:
            return Response({"error": "support_only"}, status=status.HTTP_403_FORBIDDEN)
        access = support_access_for(actor.wallet)
        assert access is not None  # sign_in refuses support without it
        staff = User.objects.filter(pk=actor.staff_user_id).first()
        return Response(
            {
                "ownerAddress": actor.wallet,
                "attesters": owner_attesters(actor.wallet),
                "staffName": (staff.name or staff.get_username()) if staff else None,
                "canCreate": access.can_create,
                "canTurnOn": access.can_turn_on,
                "premium": wallet_is_premium(actor.wallet),
                "grantActive": is_grant_active(get_grant_for_wallet(actor.wallet)),
            },
        )


def owner_attesters(wallet: str) -> list[str]:
    """
    Addresses whose attestations are the owner's records: the wallet, the managed
    account the owner's app reported, and the one on their grant if it differs.
    """
    addresses = [wallet.lower()]
    reported = OwnerManagedAccount.objects.filter(wallet_address=wallet.lower()).first()
    grant = get_grant_for_wallet(wallet)
    for managed in (
        reported.managed_address if reported else "",
        grant.managed_address if grant else "",
    ):
        if managed and managed.lower() not in addresses:
            addresses.append(managed.lower())
    return addresses


class ManagedAccountView(WalletAPIView):
    """
    The owner's app reports the managed account that attests its records, at billing
    sign-in, so support mode can find them (0219). Billing JWT only. Trusted as given,
    as the grant's managed address is: a wrong one only hides the owner's own records
    from support.
    """

    def put(self, request: Request) -> Response:
        wallet = self.wallet
        managed = (
            request.data.get("managedAddress")
            if isinstance(request.data, dict)
            else None
        )
        if not (
            isinstance(managed, str) and EXECUTOR_ADDRESS_RE.match(managed.strip())
        ):
            return Response(
                {"error": "Invalid managedAddress"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        OwnerManagedAccount.objects.update_or_create(
            wallet_address=wallet.lower(),
            defaults={"managed_address": managed.strip().lower()},
        )
        return Response(status=status.HTTP_204_NO_CONTENT)


def _pipeline_update(
    pipeline: FeedPipeline,
    update_id: str,
) -> tuple[FeedItemUpdate | None, Response | None]:
    parsed = _parse_pipeline_id(update_id)
    update = (
        FeedItemUpdate.objects.select_related("run", "run__pipeline")
        .filter(pk=parsed, run__pipeline=pipeline)
        .first()
        if parsed
        else None
    )
    if update is None:
        return None, Response(
            {"error": "Update not found"},
            status=status.HTTP_404_NOT_FOUND,
        )
    return update, None


class ItemUpdatesAPIView(OwnerOrSupportAPIView):
    """404 wherever the ``feed-item-updates`` flag is off, whoever asks (0269)."""

    def sign_in(self, request: Request) -> None:
        if not feature_on(UPDATES_FLAG):
            raise RefusedError(
                Response({"error": "Not found"}, status=status.HTTP_404_NOT_FOUND),
            )
        super().sign_in(request)


class FeedUpdatesView(ItemUpdatesAPIView):
    """Changes in the feed to published items, newest first (0269)."""

    def get(self, request: Request, pipeline_id: str) -> Response:
        actor = self.actor
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        updates = FeedItemUpdate.objects.filter(run__pipeline=pipeline).select_related(
            "run",
            "run__pipeline",
        )
        if request.query_params.get("status"):
            updates = updates.filter(status=request.query_params["status"])
        return Response({"updates": [update_to_dict(u) for u in updates[:50]]})


class FeedUpdatePublishView(ItemUpdatesAPIView):
    """
    Publish update on a held change (0269). Support needs Turn on and an active
    grant, as Try again does (0250); a hold over the owner's own edit is theirs alone.
    """

    def post(
        self,
        request: Request,
        pipeline_id: str,
        update_id: str,
    ) -> Response:
        actor = self.actor
        premium_err = _require_premium(actor.wallet)
        if premium_err:
            return premium_err
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        refusal = _support_publish_refusal(actor)
        if refusal:
            return refusal
        update, update_err = _pipeline_update(pipeline, update_id)
        if update_err:
            return update_err
        assert update is not None
        try:
            update = publish_held_update(update, by_owner=not actor.is_support)
        except UpdateActionRefusedError as exc:
            code = (
                status.HTTP_403_FORBIDDEN
                if actor.is_support
                and update.hold_reason in {"owner_edited", "head_unknown"}
                else status.HTTP_409_CONFLICT
            )
            return Response({"error": str(exc)}, status=code)
        record_support_update_publish(pipeline, actor, [update.pk])
        return Response({"update": update_to_dict(update)})


class FeedUpdateLeaveView(ItemUpdatesAPIView):
    """Leave it: the post keeps what it has until the item changes again (0269)."""

    def post(self, request: Request, pipeline_id: str, update_id: str) -> Response:
        # Publishes nothing: no Premium check, and Support access is enough.
        actor = self.actor
        pipeline, pipe_err = _owned_pipeline(actor.wallet, pipeline_id)
        if pipe_err:
            return pipe_err
        assert pipeline is not None
        update, update_err = _pipeline_update(pipeline, update_id)
        if update_err:
            return update_err
        assert update is not None
        try:
            update = leave_update(update)
        except UpdateActionRefusedError as exc:
            return Response({"error": str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({"update": update_to_dict(update)})
