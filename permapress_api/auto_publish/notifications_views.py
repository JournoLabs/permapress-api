"""
The page a notification's unsubscribe link opens (0223). No sign-in: the token in the
link is the authorization, and it can switch one email kind for one wallet.

A GET never changes anything, because mail scanners and link previews fetch every link
in a message. Turn off is a POST, and so is the mail client's own one-click
Unsubscribe (List-Unsubscribe-Post), which posts to the same URL.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods
from django.views.decorators.http import require_POST

from permapress_api.auto_publish.models import NotificationPreference

if TYPE_CHECKING:
    from django.http import HttpRequest
    from django.http import HttpResponse

TEMPLATE = "notifications/unsubscribe.html"

# What each kind's email is about, for the page's one sentence.
ABOUT: dict[str, str] = {
    NotificationPreference.Kind.SUPPORT_CHANGES.value: (
        "You won't get an email when PermaPress support changes one of your "
        "Auto-publish feeds."
    ),
    NotificationPreference.Kind.SUPPORT_REQUESTS.value: (
        "You won't get an email when PermaPress support asks you to do something in "
        "the app. The request still waits there."
    ),
    NotificationPreference.Kind.REPUBLISH.value: (
        "You won't get an email when a Re-publish finishes or stops for its key."
    ),
    NotificationPreference.Kind.FEED_LINK.value: (
        "You won't get an email when new items are held because their site doesn't "
        "link to your PermaPress page. They still wait in the app."
    ),
}


def _page(
    request: HttpRequest,
    preference: NotificationPreference | None,
    state: str,
    status: int = 200,
) -> HttpResponse:
    context = {"state": state}
    if preference is not None:
        context |= {
            "kind": preference.get_kind_display(),
            "about": ABOUT.get(preference.kind, ""),
            "token": preference.unsubscribe_token,
        }
    return render(request, TEMPLATE, context, status=status)


def _preference(token: str) -> NotificationPreference | None:
    return NotificationPreference.objects.filter(unsubscribe_token=token).first()


def _switch(preference: NotificationPreference, *, enabled: bool) -> None:
    if preference.enabled != enabled:
        preference.enabled = enabled
        preference.save(update_fields=["enabled", "updated_at"])


# No CSRF token: this page has no session, and the unguessable token is the
# authorization. The mail client's one-click POST couldn't carry one anyway.
@csrf_exempt
@require_http_methods(["GET", "POST"])
def turn_off(request: HttpRequest, token: str) -> HttpResponse:
    preference = _preference(token)
    if preference is None:
        return _page(request, None, "unknown", status=404)
    if request.method == "POST":
        _switch(preference, enabled=False)
        return _page(request, preference, "off")
    return _page(request, preference, "off" if not preference.enabled else "ask")


@csrf_exempt
@require_POST
def turn_on(request: HttpRequest, token: str) -> HttpResponse:
    """Turn back on (principle 20: undo, not confirm)."""
    preference = _preference(token)
    if preference is None:
        return _page(request, None, "unknown", status=404)
    _switch(preference, enabled=True)
    return _page(request, preference, "on")
