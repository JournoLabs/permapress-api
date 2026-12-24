"""The base for views the owner or PermaPress support may call (0219)."""

from __future__ import annotations

from typing import TYPE_CHECKING

from rest_framework import status
from rest_framework.response import Response

from permapress_api.auto_publish.support import Actor
from permapress_api.auto_publish.support import SupportTokenError
from permapress_api.auto_publish.support import staff_user_is_active
from permapress_api.auto_publish.support import support_access_for
from permapress_api.auto_publish.support import verify_support_token
from permapress_api.billing.auth import RefusedError
from permapress_api.billing.auth import SignedInAPIView
from permapress_api.billing.auth import bearer_token
from permapress_api.billing.auth import wallet_from_request
from permapress_api.billing.auth import wallet_from_token

if TYPE_CHECKING:
    from rest_framework.request import Request


class OwnerOrSupportAPIView(SignedInAPIView):
    """
    The owner with their billing JWT, or PermaPress support with a support token for
    an owner whose Support access is on (0219); the handler reads ``self.actor``.
    What support may then do is the handler's to check.
    """

    actor: Actor
    # Methods that take the billing JWT alone. A support token gets a 401 there.
    owner_only_methods: tuple[str, ...] = ()

    def sign_in(self, request: Request) -> None:
        if request.method in self.owner_only_methods:
            wallet, err = wallet_from_request(request)
            actor = Actor(wallet=wallet) if wallet else None
        else:
            actor, err = _actor_from_request(request)
        if err:
            raise RefusedError(err)
        assert actor is not None
        self.actor = actor


def _actor_from_request(request: Request) -> tuple[Actor | None, Response | None]:
    """
    The owner with their billing JWT, or PermaPress support with a support token for
    an owner whose Support access is on (0219). Access is read on every request, so
    a switch the owner turns off takes effect on support's next one.
    """
    token = bearer_token(request)
    if not token:
        return None, Response(
            {"error": "Unauthorized"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    wallet = wallet_from_token(token)
    if wallet is not None:
        return Actor(wallet=wallet), None
    try:
        actor = verify_support_token(token)
    except SupportTokenError:
        return None, Response(
            {"error": "Invalid token"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    # A token outlives a staff user who has since left or lost staff: check each time.
    if not staff_user_is_active(actor.staff_user_id):
        return None, Response(
            {"error": "Invalid token"},
            status=status.HTTP_401_UNAUTHORIZED,
        )
    access = support_access_for(actor.wallet)
    if access is None or not access.enabled:
        return None, support_refused("support_access_off")
    return actor, None


def support_refused(error: str) -> Response:
    """A support write the owner's switches don't allow (0219), or 0224's limit."""
    code = (
        status.HTTP_409_CONFLICT
        if error in {"support_feed_is_on", "grant_inactive"}
        else status.HTTP_403_FORBIDDEN
    )
    return Response({"error": error}, status=code)
