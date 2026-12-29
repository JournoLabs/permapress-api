# ruff: noqa: RUF001 -- the reasons are shown to the reader with the app's typography
"""Handles: short @ addresses for an account's pages (permapress 0281-0285, 0303)."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.db import IntegrityError
from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from permapress_api.auto_publish.models import current_chain_id
from permapress_api.billing.auth import PublicAPIView
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import WalletAPIView
from permapress_api.billing.auth import json_object
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.billing.models import Subscription
from permapress_api.features import feature_served
from permapress_api.handles import chain
from permapress_api.handles import rules
from permapress_api.handles.models import Handle
from permapress_api.handles.models import HandleChange
from permapress_api.handles.purchase import CHAIN_UNAVAILABLE
from permapress_api.handles.purchase import check_target
from permapress_api.handles.purchase import error
from permapress_api.handles.purchase import free_handle
from permapress_api.handles.purchase import handles_off_for
from permapress_api.handles.purchase import purchase_available
from permapress_api.throttles import AddressThrottle
from permapress_api.throttles import LimitedAPIView
from permapress_api.throttles import WalletThrottle

if TYPE_CHECKING:
    from datetime import datetime

    from rest_framework.request import Request

logger = logging.getLogger(__name__)

# Premium includes one claim per account, ever; more are bought (0303).
INCLUDED_WITH_PREMIUM = 1

PURCHASE_REQUIRED = "This handle is bought in Checkout."
RETIRED = "This handle is retired."
UNDO_EXPIRED = "A claim can be undone only in its first minute."
BOUGHT_NO_UNDO = "A bought handle can’t be undone."
NO_CHANGES_LEFT = "This handle has opened three pages this year."


class HandlesFlagMixin(APIView):
    """404 wherever the ``handles`` flag isn't served, whatever the method (0291)."""

    def initial(self, request, *args, **kwargs):
        if not feature_served("handles"):
            raise Http404
        super().initial(request, *args, **kwargs)


class HandlesView(HandlesFlagMixin, WalletAPIView):
    """A signed-in handles endpoint. Where handles are on for testers only (0305), it
    also answers 404 to a wallet that isn't a tester for them."""

    def sign_in(self, request: Request) -> None:
        super().sign_in(request)
        off = handles_off_for(self.wallet)
        if off:
            raise RefusedError(off)


def _opens_until(row: Handle):
    return row.retired_at + rules.RETIRED_OPENS_FOR if row.retired_at else None


def _changes(row: Handle, now: datetime) -> tuple[int, datetime | None]:
    """Changes left in the rolling year, and when the next opens if none are (0303)."""
    since = now - rules.CHANGE_WINDOW
    counted = list(
        HandleChange.objects.filter(handle=row, counted=True, changed_at__gt=since)
        .order_by("changed_at")
        .values_list("changed_at", flat=True),
    )
    left = max(rules.CHANGES_PER_YEAR - len(counted), 0)
    if left:
        return left, None
    return 0, counted[-rules.CHANGES_PER_YEAR] + rules.CHANGE_WINDOW


def _row_json(row: Handle) -> dict:
    left, next_on = _changes(row, timezone.now())
    return {
        "handle": row.handle,
        "seedUid": row.seed_uid,
        "schema": row.schema,
        "kind": row.kind,
        "claimedAt": row.claimed_at,
        "retiredAt": row.retired_at,
        "opensUntil": _opens_until(row),
        "changesLeft": left,
        "nextChangeOn": next_on,
    }


def _wallet_handles(wallet: str):
    return Handle.objects.filter(wallet_address=wallet, chain_id=current_chain_id())


def _used(wallet: str) -> int:
    """The included claim is used once, ever: a retired included handle still counts."""
    return _wallet_handles(wallet).filter(kind="included").count()


def _owned(wallet: str, raw: str, *, lock: bool = False) -> Handle:
    """The wallet's handle, or 404. ``lock`` holds the row until the transaction ends,
    so what the caller decides on stays true while it writes."""
    rows = _wallet_handles(wallet)
    if lock:
        rows = rows.select_for_update()
    try:
        return rows.get(handle=rules.normalize(raw))
    except Handle.DoesNotExist as e:
        raise Http404 from e


def _purchase_required() -> Response:
    return error(
        "purchase_required",
        PURCHASE_REQUIRED,
        status.HTTP_402_PAYMENT_REQUIRED,
    )


class HandleCheckWalletThrottle(WalletThrottle):
    scope = "handle_check"
    rate_setting = "HANDLE_CHECK_THROTTLE_RATE"


class HandleCheckIPThrottle(AddressThrottle):
    scope = "handle_check_ip"
    rate_setting = "HANDLE_CHECK_IP_THROTTLE_RATE"


class HandleCheckView(LimitedAPIView, HandlesView):
    throttle_classes = [HandleCheckWalletThrottle, HandleCheckIPThrottle]

    def get(self, request: Request) -> Response:
        raw = request.query_params.get("handle")
        if raw is None:
            return Response(
                {"error": "Missing handle"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        return Response(rules.check(raw).as_json())


class HandleListView(HandlesView):
    def get(self, request: Request) -> Response:
        wallet = self.wallet
        return Response(
            {
                "handles": [_row_json(r) for r in _wallet_handles(wallet)],
                "included": INCLUDED_WITH_PREMIUM if wallet_is_premium(wallet) else 0,
                "used": _used(wallet),
                "purchaseAvailable": purchase_available(),
            },
        )

    def post(self, request: Request) -> Response:
        """The included claim (0303). Any other is bought through Checkout."""
        wallet = self.wallet
        handle, handle_err = free_handle(json_object(request).get("handle"))
        if handle_err:
            return handle_err
        assert handle is not None
        if not wallet_is_premium(wallet) or _used(wallet) >= INCLUDED_WITH_PREMIUM:
            return _purchase_required()
        target, target_err = check_target(wallet, json_object(request).get("seedUid"))
        if target_err:
            return target_err
        assert target is not None
        now = timezone.now()
        try:
            with transaction.atomic():
                # One claim at a time per wallet: two tabs can't both use the claim.
                Subscription.objects.select_for_update().filter(pk=wallet).first()
                if _used(wallet) >= INCLUDED_WITH_PREMIUM:
                    return _purchase_required()
                row = Handle.objects.create(
                    handle=handle,
                    wallet_address=wallet,
                    seed_uid=target.seed_uid,
                    schema=target.schema,
                    kind="included",
                    claimed_at=now,
                    pointed_at=now,
                )
        except IntegrityError:
            return error("taken", rules.TAKEN, status.HTTP_409_CONFLICT)
        return Response(_row_json(row), status=status.HTTP_201_CREATED)


def _went_away(wallet: str, row: Handle) -> bool:
    """Whether the page the handle opens is no longer one it could be pointed at."""
    try:
        chain.check_target(wallet, row.seed_uid)
    except chain.TargetRefusedError:
        return True
    return False


def _point(
    wallet: str,
    handle: str,
    target: chain.Target,
    gone_uid: str | None,
) -> Response:
    """
    Point the handle at ``target``. PATCH's chain reads hold no lock, so a retire or a
    repeat of the request may have landed since: decide again on the locked row. Leaving
    ``gone_uid``, the page the chain showed had gone away, is free.
    """
    with transaction.atomic():
        row = _owned(wallet, handle, lock=True)
        if row.retired_at:
            return error("retired", RETIRED, status.HTTP_409_CONFLICT)
        if target.seed_uid == row.seed_uid:
            return Response(_row_json(row))
        free = row.seed_uid == gone_uid
        now = timezone.now()
        last = (
            HandleChange.objects.filter(handle=row, counted=True)
            .order_by("-changed_at")
            .first()
        )
        undo = (
            last is not None
            and (now - last.changed_at).total_seconds() <= rules.UNDO_SECONDS
            and last.from_seed_uid == target.seed_uid
        )
        if undo:
            assert last is not None
            last.counted = False
            last.save(update_fields=["counted"])
        else:
            left, next_on = _changes(row, now)
            if not left and not free:
                return Response(
                    {
                        "error": "no_changes_left",
                        "reason": NO_CHANGES_LEFT,
                        "nextChangeOn": next_on,
                    },
                    status=status.HTTP_409_CONFLICT,
                )
            HandleChange.objects.create(
                handle=row,
                changed_at=now,
                from_seed_uid=row.seed_uid,
                to_seed_uid=target.seed_uid,
                counted=not free,
            )
        row.seed_uid = target.seed_uid
        row.schema = target.schema
        row.pointed_at = now
        row.save(update_fields=["seed_uid", "schema", "pointed_at"])
    return Response(_row_json(row))


class HandleDetailView(HandlesView):
    def patch(self, request: Request, handle: str) -> Response:
        """
        Point the handle elsewhere: three counted changes in any 365 days (0303). The
        toast's Undo, a move back inside the minute, uncounts the change it undoes.
        """
        wallet = self.wallet
        row = _owned(wallet, handle)
        if row.retired_at:
            return error("retired", RETIRED, status.HTTP_409_CONFLICT)
        target, target_err = check_target(wallet, json_object(request).get("seedUid"))
        if target_err:
            return target_err
        assert target is not None
        if target.seed_uid == row.seed_uid:
            return Response(_row_json(row))
        try:
            went_away = _went_away(wallet, row)
        except chain.ChainUnavailableError:
            logger.warning(
                "handles: chain read failed for %s",
                row.seed_uid,
                exc_info=True,
            )
            return error(
                "chain_unavailable",
                CHAIN_UNAVAILABLE,
                status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        gone_uid = row.seed_uid if went_away else None
        return _point(wallet, handle, target, gone_uid)

    def delete(self, request: Request, handle: str) -> Response:
        """
        Undo of an included claim (0285), which gives the claim back. The only time a
        handle row is deleted. A bought claim has no Undo: Checkout was its confirm.
        """
        wallet = self.wallet
        with transaction.atomic():
            row = _owned(wallet, handle, lock=True)
            if row.retired_at:
                return error("retired", RETIRED, status.HTTP_409_CONFLICT)
            if row.kind == "bought":
                return error("bought", BOUGHT_NO_UNDO, status.HTTP_409_CONFLICT)
            age = (timezone.now() - row.claimed_at).total_seconds()
            if age > rules.UNDO_SECONDS:
                return error("undo_expired", UNDO_EXPIRED, status.HTTP_409_CONFLICT)
            row.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class HandleRetireView(HandlesView):
    """
    Retire a handle (0284, 0303): it opens its page for a year, then 404s, and is
    never claimable again. No money comes back, and the included claim isn't given
    back either.
    """

    def post(self, request: Request, handle: str) -> Response:
        wallet = self.wallet
        with transaction.atomic():
            row = _owned(wallet, handle, lock=True)
            if row.retired_at:
                return error("retired", RETIRED, status.HTTP_409_CONFLICT)
            row.retired_at = timezone.now()
            row.save(update_fields=["retired_at"])
        return Response(_row_json(row))


class HandleResolveView(HandlesFlagMixin, PublicAPIView):
    """The site's one call: which page ``/@{handle}`` opens. No auth."""

    def get(self, request: Request, handle: str) -> Response:
        try:
            row = Handle.objects.get(
                handle=rules.normalize(handle),
                chain_id=current_chain_id(),
            )
        except Handle.DoesNotExist as e:
            raise Http404 from e
        until = _opens_until(row)
        # Read-time, so 0284's year needs no scheduled job.
        if until is not None and timezone.now() >= until:
            raise Http404
        return Response({"seedUid": row.seed_uid, "schema": row.schema})
