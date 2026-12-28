"""``/api/auto-publish/links``: a feed's link back, for the Feed step (permapress 0345).

The owner or support, with Premium. 404 where the ``feed-link-back`` flag is off for the
wallet, and for another wallet's link.
"""

from __future__ import annotations

import re
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from django.db import transaction
from django.db.models import F
from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.auth import OwnerOrSupportAPIView
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.site_migration.fetching import REQUEST_BUDGET_S
from permapress_api.auto_publish.site_migration.fetching import Fetcher
from permapress_api.auto_publish.site_migration.fetching import OverBudgetError
from permapress_api.auto_publish.site_migration.urls import ScopeRefusedError
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import json_object
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.features import feature_on

if TYPE_CHECKING:
    from rest_framework.request import Request

FEED_URL_MAX = 2048
_SEED_UID_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _error(message: str, code: int) -> Response:
    return Response({"error": message}, status=code)


class FeedLinkAPIView(OwnerOrSupportAPIView):
    def sign_in(self, request: Request) -> None:
        super().sign_in(request)
        wallet = self.actor.wallet
        if not feature_on(feed_links.FLAG, wallet):
            raise RefusedError(_error("Not found", status.HTTP_404_NOT_FOUND))
        if not wallet_is_premium(wallet):
            raise RefusedError(_error("Premium required", status.HTTP_403_FORBIDDEN))

    def link(self, link_id: int) -> FeedLink | None:
        return (
            FeedLink.objects.on_this_chain()
            .filter(pk=link_id, wallet_address=self.actor.wallet.lower())
            .first()
        )


def _drop_unread(link: FeedLink) -> None:
    """An address no feed was ever read from, such as one half typed, keeps no row."""
    FeedLink.objects.filter(pk=link.pk, site="", checked_at__isnull=True).delete()


class FeedLinksView(FeedLinkAPIView):
    def post(self, request: Request) -> Response:
        data = json_object(request)
        feed_url = data.get("feedUrl")
        publication = data.get("publicationSeedUid")
        if not isinstance(feed_url, str) or not _is_address(feed_url.strip()):
            return _error("Missing feedUrl", status.HTTP_400_BAD_REQUEST)
        if not isinstance(publication, str) or not _SEED_UID_RE.match(
            publication.strip(),
        ):
            return _error("Missing publicationSeedUid", status.HTTP_400_BAD_REQUEST)
        link = feed_links.link_for(self.actor.wallet, publication, feed_url)
        if not link.site:
            try:
                feed_links.read_feed(link, Fetcher(budget_s=REQUEST_BUDGET_S))
            except feed_links.FeedUnreadError as exc:
                _drop_unread(link)
                return _error(
                    feed_links.FEED_UNREAD.format(why=exc.why),
                    status.HTTP_502_BAD_GATEWAY,
                )
            except OverBudgetError:
                _drop_unread(link)
                return _error(
                    feed_links.FEED_UNREAD.format(why="it didn't answer in time"),
                    status.HTTP_502_BAD_GATEWAY,
                )
            except ScopeRefusedError as exc:
                _drop_unread(link)
                return _error(exc.reason, status.HTTP_400_BAD_REQUEST)
            link.save(update_fields=["site", "own_page", "names_many"])
        now = timezone.now()
        feed_links.show_phrase(link, now)
        return Response(feed_links.link_to_dict(link, now))


class FeedLinkView(FeedLinkAPIView):
    def get(self, request: Request, link_id: int) -> Response:
        link = self.link(link_id)
        if link is None:
            return _error("Not found", status.HTTP_404_NOT_FOUND)
        return Response(feed_links.link_to_dict(link, timezone.now()))


class FeedLinkCheckView(FeedLinkAPIView):
    def post(self, request: Request, link_id: int) -> Response:
        from permapress_api.auto_publish.tasks import check_feed_link  # noqa: PLC0415

        link = self.link(link_id)
        if link is None:
            return _error("Not found", status.HTTP_404_NOT_FOUND)
        now = timezone.now()
        # The condition of feed_links.checking, so of two presses one starts a check.
        started = (
            FeedLink.objects.filter(pk=link.pk)
            .filter(
                Q(check_started_at__isnull=True)
                | Q(check_started_at__lt=now - feed_links.CHECK_GIVEN_UP)
                | Q(checked_at__gte=F("check_started_at")),
            )
            .update(check_started_at=now)
        )
        if not started:
            return _error("A check is already running.", status.HTTP_409_CONFLICT)
        transaction.on_commit(lambda: check_feed_link.delay(link.pk, asked=True))
        link.refresh_from_db()
        return Response(
            feed_links.link_to_dict(link, now),
            status=status.HTTP_202_ACCEPTED,
        )


def _is_address(url: str) -> bool:
    if not url or len(url) > FEED_URL_MAX:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)
