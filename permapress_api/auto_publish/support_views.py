"""
Staff entry points to support mode (0219): **Open in app** and **New Auto-publish for
this wallet** on the pipeline admin. Each mints a support token for the owner and sends
staff to the app with it in the URL fragment, which servers and proxies don't log.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.conf import settings
from django.contrib.admin.views.decorators import staff_member_required
from django.http import HttpResponse
from django.http import HttpResponseRedirect

from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.support import sign_support_token
from permapress_api.auto_publish.support import support_access_for
from permapress_api.auto_publish.support import support_tokens_available

if TYPE_CHECKING:
    from django.http import HttpRequest

logger = logging.getLogger(__name__)

ACCESS_OFF = (
    "Support access is off for this wallet. Only the owner can turn it back on, "
    "from Settings in PermaPress."
)


def _refused(message: str, code: int = 403) -> HttpResponse:
    return HttpResponse(message, status=code, content_type="text/plain; charset=utf-8")


def _to_app(request: HttpRequest, wallet: str, path: str) -> HttpResponse:
    if not support_tokens_available():
        return _refused("Support tokens are off: SUPPORT_JWT_SECRET is not set.", 503)
    staff_user_id = request.user.pk
    assert isinstance(staff_user_id, int)  # staff_member_required: a saved user
    token = sign_support_token(staff_user_id=staff_user_id, wallet=wallet)
    logger.info("Support token for %s minted by staff user %s", wallet, staff_user_id)
    base = settings.AUTH_DOMAIN.rstrip("/")
    return HttpResponseRedirect(f"{base}{path}#support={token}")


@staff_member_required
def open_pipeline(request: HttpRequest, pipeline_id: int) -> HttpResponse:
    """Open in app: the owner's pipeline in support mode."""
    pipeline = FeedPipeline.objects.on_this_chain().filter(pk=pipeline_id).first()
    if pipeline is None:
        return _refused("No such pipeline on this chain.", 404)
    access = support_access_for(pipeline.wallet_address)
    if access is None or not access.enabled:
        return _refused(ACCESS_OFF)
    return _to_app(request, pipeline.wallet_address, f"/auto-publish/{pipeline.pk}")


@staff_member_required
def new_pipeline(request: HttpRequest, wallet: str) -> HttpResponse:
    """New Auto-publish for this wallet: an empty feed map, which saves off (0219)."""
    access = support_access_for(wallet)
    if access is None or not access.enabled:
        return _refused(ACCESS_OFF)
    if not access.can_create:
        return _refused(
            "The owner hasn't let support create Auto-publish. "
            "Only the owner can change that, from Settings in PermaPress.",
        )
    return _to_app(request, access.wallet_address, "/auto-publish/new")
