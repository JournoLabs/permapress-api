"""
Support requests (0261): actions PermaPress support asks an owner to take with one
press in the app.

The actions are a fixed registry. Staff pick keys in the admin; the words the owner
reads live here and are reviewed like any product copy, because the press signs with
the owner's account without a wallet prompt. Each action has a check, and an action
is done when its check says so, whoever did it (0192). The app runs the actions as a
durable run and reports each one; the report is never taken as proof.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from dataclasses import field
from typing import TYPE_CHECKING
from typing import Any

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.db import transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import dateformat
from django.utils import timezone

from permapress_api.auto_publish.constants import OFF_KEY_EXPOSED
from permapress_api.auto_publish.grants import get_grant_for_wallet
from permapress_api.auto_publish.grants import is_grant_active
from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import NotificationPreference
from permapress_api.auto_publish.models import PublishAutomationGrant
from permapress_api.auto_publish.models import SessionKeyRemoval
from permapress_api.auto_publish.models import SupportRequest
from permapress_api.auto_publish.notifications import SUPPORT_REQUESTS
from permapress_api.auto_publish.notifications import is_enabled
from permapress_api.auto_publish.notifications import preference_for
from permapress_api.auto_publish.notifications import unsubscribe_url
from permapress_api.auto_publish.services import feed_label
from permapress_api.auto_publish.support import support_access_for
from permapress_api.billing.entitlement import wallet_is_premium
from permapress_api.features import feature_on

if TYPE_CHECKING:
    from collections.abc import Callable

logger = logging.getLogger(__name__)

REMOVE_OLD_KEY = "remove_old_key"
RENEW_AUTOMATION = "renew_automation"
TURN_FEEDS_ON = "turn_feeds_on"
RETRY_FAILED = "retry_failed"
SUPPORT_ACCESS_ON = "support_access_on"

# How many failed items one request tries again, and how many titles it names.
MAX_RETRY_RUNS = 50
TITLES_SHOWN = 3


@dataclass(frozen=True, slots=True)
class Check:
    """What the server can see about one action for one wallet."""

    # Done: nothing left to do. Not done and not available: it can't be asked for.
    done: bool
    available: bool
    # For staff, in the admin: why.
    fact: str
    extra: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Action:
    key: str
    # What staff tick.
    staff_label: str
    # What the owner reads. `{n}` is filled from the check where an action counts.
    title: str
    sentence: str
    verb: str
    doing: str
    finished: str
    failed: str
    check: Callable[[str, SupportRequest | None], Check]
    # What the owner reads instead of `sentence` when the check sets extra["exposed"]:
    # the server revoked the key, not the owner (0313).
    exposed_sentence: str = ""


# ---- checks ---------------------------------------------------------------------


def _executor() -> str:
    return (settings.SEED_EXECUTOR_ADDRESS or "").strip().lower()


def grant_is_current(grant: PublishAutomationGrant | None) -> bool:
    """Active, unexpired and enrolled for the executor the app uses now."""
    executor = _executor()
    return (
        is_grant_active(grant)
        and bool(executor)
        and grant is not None
        and grant.executor_address == executor
    )


def _unavailable(fact: str) -> Check:
    return Check(done=False, available=False, fact=fact)


def _needed(fact: str, **extra: Any) -> Check:
    return Check(done=False, available=True, fact=fact, extra=extra)


def _done(fact: str) -> Check:
    return Check(done=True, available=False, fact=fact)


def check_renew_automation(wallet: str, _request: SupportRequest | None) -> Check:  # noqa: PLR0911
    if not wallet_is_premium(wallet):
        return _unavailable("Premium isn't active, so the key can't be renewed.")
    grant = get_grant_for_wallet(wallet)
    if grant is None:
        return _unavailable("No key to reconnect: Auto-publish was never turned on.")
    exposed = (
        _exposure_of(grant)
        if grant.status == PublishAutomationGrant.Status.REVOKED
        else None
    )
    if grant.status == PublishAutomationGrant.Status.REVOKED and exposed is None:
        return _unavailable(
            "The owner disconnected automation. Reconnecting is theirs to start.",
        )
    executor = _executor()
    if not executor:
        return _unavailable(
            "Can't check: MODULAR_ACCOUNT_MODULE_CONTRACT isn't set for Django.",
        )
    if exposed is not None:
        return _needed(
            "Needed. The key was revoked when PermaPress stopped using it "
            f"({exposed.opened_at:%d %b %Y}).",
            exposed=True,
        )
    until = f"{grant.expires_at:%d %b %Y}" if grant.expires_at else "no expiry"
    if grant_is_current(grant):
        return _done(f"Active on the current executor until {until}.")
    if grant.status == PublishAutomationGrant.Status.PENDING_ENROLL:
        return _needed("Needed. Enrolling started and didn't finish.")
    if not is_grant_active(grant):
        return _needed(f"Needed. The key expired ({until}).")
    enrolled_for = grant.executor_address or "an executor from before 0009"
    return _needed(
        f"Needed. The key was enrolled for {enrolled_for}; the app uses {executor}.",
    )


def _exposure_of(grant: PublishAutomationGrant) -> SessionKeyRemoval | None:
    """
    The removal record that names the grant's key, open or closed: the server revoked
    it (0301). The owner's own Disconnect never opens one (0313).
    """
    if not grant.session_key_address:
        return None
    return (
        SessionKeyRemoval.objects.filter(
            chain_id=grant.chain_id,
            session_key_address=grant.session_key_address,
        )
        .order_by("opened_at")
        .first()
    )


def keys_to_remove(wallet: str):
    """
    The wallet's open removal records on this chain that haven't expired. The app's
    list closes an expired one on its next read; it is not the owner's to remove.
    """
    return SessionKeyRemoval.objects.on_this_chain().filter(
        Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
        wallet_address=wallet.lower(),
        closed_at__isnull=True,
    )


def check_remove_old_key(wallet: str, _request: SupportRequest | None) -> Check:
    # The owner's removal goes through keys-to-remove, which this flag serves (0301).
    if not feature_on("owner-removes-key"):
        return _unavailable("Can't be asked for here: owner-removes-key is off.")
    records = list(keys_to_remove(wallet).order_by("opened_at"))
    if not records:
        return _done("No key is waiting to be removed from this account.")
    n = len(records)
    return _needed(
        f"Needed. {n} key{'s' if n != 1 else ''} to remove, the first asked for "
        f"{records[0].opened_at:%d %b %Y}.",
    )


def _off_feeds(wallet: str):
    return FeedPipeline.objects.on_this_chain().filter(
        wallet_address=wallet.lower(),
        enabled=False,
    )


def check_turn_feeds_on(wallet: str, request: SupportRequest | None) -> Check:
    if not wallet_is_premium(wallet):
        return _unavailable("Premium isn't active, so no feed can be turned on.")
    if request is None:
        feeds = list(_off_feeds(wallet).order_by("-turned_off_at", "pk"))
        if not feeds:
            return _unavailable("No feed is off.")
        exposed = sum(1 for feed in feeds if feed.off_reason == OFF_KEY_EXPOSED)
        plural = "s" if len(feeds) != 1 else ""
        return _needed(
            f"Available. {len(feeds)} feed{plural} off, {exposed} turned off when "
            "PermaPress stopped using the key.",
            feeds=[(feed, feed.off_reason == OFF_KEY_EXPOSED) for feed in feeds],
        )
    # A feed the owner turned on, or deleted, no longer holds the request.
    still = list(
        _off_feeds(wallet)
        .filter(pk__in=request.turn_on_pipeline_ids)
        .order_by("-turned_off_at", "pk"),
    )
    if not still:
        return _done("Every feed it named is on, or was deleted.")
    return _needed(
        f"{len(still)} still off.",
        feeds=[(feed, feed.off_reason == OFF_KEY_EXPOSED) for feed in still],
    )


def _retryable(runs):
    """
    Failed runs the owner's Try again would take (services.retry_run): on a feed that
    is on, and not waiting for support to check what landed under its nonce key.
    """
    return runs.filter(
        status=FeedItemRun.Status.FAILED,
        pipeline__enabled=True,
        needs_check=False,
    )


def failed_runs(wallet: str) -> list[FeedItemRun]:
    return list(
        _retryable(
            FeedItemRun.objects.filter(
                pipeline__wallet_address=wallet.lower(),
                pipeline__chain_id=settings.CHAIN_ID,
            ),
        )
        .select_related("pipeline")
        .order_by("-created_at")[:MAX_RETRY_RUNS],
    )


def check_retry_failed(wallet: str, request: SupportRequest | None) -> Check:
    if not wallet_is_premium(wallet):
        return _unavailable("Premium isn't active, so nothing can be retried.")
    if request is None:
        runs = failed_runs(wallet)
        if not runs:
            return _unavailable(
                "No failed items Try again can take: none on a feed that's on, or "
                "each waits for support to check it.",
            )
        plural = "s" if len(runs) != 1 else ""
        return _needed(f"Needed. {len(runs)} failed item{plural}.", runs=runs)
    # A run that left Try again's reach since (its feed turned off, or it needs a
    # check) can't be done by the owner's press, so it no longer holds the request.
    still = list(
        _retryable(FeedItemRun.objects.filter(pk__in=request.retry_run_ids)).order_by(
            "-created_at",
        ),
    )
    if not still:
        return _done("Every item it named has been tried again, or can't be now.")
    return _needed(f"{len(still)} still failed.", runs=still)


def check_support_access_on(wallet: str, _request: SupportRequest | None) -> Check:
    access = support_access_for(wallet)
    if access is None:
        return _unavailable("This wallet has never been Premium.")
    if access.enabled:
        return _done("Support access is on.")
    return _needed("Available. Support access is off for this wallet.")


# Registry order is run order: the key comes before anything that publishes with it.
ACTIONS: tuple[Action, ...] = (
    Action(
        key=REMOVE_OLD_KEY,
        staff_label="Remove the old key",
        title="Remove the old key",
        sentence=(
            "PermaPress stopped using the key it held for your account. This takes "
            "that key off your account, so a copy of it can't publish as you. It "
            "publishes nothing."
        ),
        verb="Remove the old key",
        doing="Removing the old key",
        finished="Old key removed",
        failed="Couldn't remove the old key",
        check=check_remove_old_key,
    ),
    Action(
        key=RENEW_AUTOMATION,
        staff_label="Reconnect automation",
        title="Reconnect automation",
        sentence=(
            "We changed the contract that publishes your feed, so the key PermaPress "
            "holds no longer works. This puts a new key on your account. Your feeds "
            "stay on, and this step publishes nothing."
        ),
        verb="Reconnect automation",
        doing="Reconnecting automation",
        finished="Automation reconnected",
        failed="Couldn't reconnect automation",
        check=check_renew_automation,
        exposed_sentence=(
            "PermaPress replaced the keys it holds, so the key on your account no "
            "longer works. This puts a new key on your account. It publishes nothing."
        ),
    ),
    Action(
        key=TURN_FEEDS_ON,
        staff_label="Turn feeds back on",
        title="Turn {n} {feeds} back on",
        sentence=(
            "These were turned off when PermaPress stopped using your old key. Each "
            "publishes what arrives in its feed from now on. Items that arrived while "
            "it was off aren't published."
        ),
        verb="Turn {n} {feeds} back on",
        doing="Turning {n} {feeds} back on",
        finished="Feeds back on",
        failed="Couldn't turn the feeds back on",
        check=check_turn_feeds_on,
    ),
    Action(
        key=RETRY_FAILED,
        staff_label="Try failed items again",
        title="Try {n} failed {items} again",
        sentence=(
            "These failed while the key was out of date. They publish under your "
            "name, as your feed would have."
        ),
        verb="Try {n} {items} again",
        doing="Trying {n} {items} again",
        finished="Items sent again",
        failed="Couldn't try the failed items again",
        check=check_retry_failed,
    ),
    Action(
        key=SUPPORT_ACCESS_ON,
        staff_label="Turn on Support access",
        title="Turn on Support access",
        sentence=(
            "Support can change and test your Auto-publish feeds while they're off. "
            "You can turn this off in Settings at any time."
        ),
        verb="Turn on Support access",
        doing="Turning on Support access",
        finished="Support access is on",
        failed="Couldn't turn on Support access",
        check=check_support_access_on,
    ),
)
ACTION_KEYS = tuple(action.key for action in ACTIONS)
_BY_KEY = {action.key: action for action in ACTIONS}


def action_for(key: str) -> Action | None:
    return _BY_KEY.get(key)


def in_registry_order(keys: list[str]) -> list[str]:
    return [key for key in ACTION_KEYS if key in keys]


# ---- requests -----------------------------------------------------------------


class SupportRequestError(ValueError):
    """A request that can't be made: an action not needed, or one already open."""


def open_request_for(wallet: str) -> SupportRequest | None:
    return (
        SupportRequest.objects.on_this_chain()
        .filter(
            wallet_address=wallet.lower(),
            done_at__isnull=True,
            withdrawn_at__isnull=True,
        )
        .first()
    )


def availability(wallet: str) -> dict[str, Check]:
    """Each action's check for a request not yet made, for the admin form."""
    return {action.key: action.check(wallet, None) for action in ACTIONS}


def validate_request(
    *,
    wallet: str,
    actions: list[str],
    reason: str,
    turn_on_pipeline_ids: list[int] | None = None,
) -> tuple[list[str], dict[str, Check]]:
    """
    The actions in registry order, and their checks, or SupportRequestError naming
    every reason the request can't be made: an action this wallet doesn't need, a
    retry with no working key, or a request already open (0261: one modal, never a
    queue).
    """
    wallet = wallet.strip().lower()
    keys = in_registry_order(actions)
    problems: list[str] = []
    if not keys:
        problems.append("Pick at least one action.")
    if not reason.strip():
        problems.append("Give a reason.")
    if open_request_for(wallet) is not None:
        problems.append("This wallet already has an open request. Withdraw it first.")
    checks = availability(wallet)
    problems.extend(
        f"{_BY_KEY[k].staff_label}: {checks[k].fact}"
        for k in keys
        if not checks[k].available
    )
    if (
        RETRY_FAILED in keys
        and RENEW_AUTOMATION not in keys
        and not grant_is_current(get_grant_for_wallet(wallet))
    ):
        problems.append(
            "Try failed items again needs a working key: tick Reconnect automation "
            "too, or the items fail again.",
        )
    if TURN_FEEDS_ON in keys and checks[TURN_FEEDS_ON].available:
        problems.extend(
            _turn_on_problems(wallet, keys, checks, turn_on_pipeline_ids or []),
        )
    if problems:
        raise SupportRequestError(" ".join(problems))
    return keys, checks


def _turn_on_problems(
    wallet: str,
    keys: list[str],
    checks: dict[str, Check],
    picked: list[int],
) -> list[str]:
    problems: list[str] = []
    if not picked:
        problems.append("Turn feeds back on: Pick the feeds to turn back on.")
    off = {feed.pk for feed, _exposed in checks[TURN_FEEDS_ON].extra["feeds"]}
    problems.extend(
        f"Turn feeds back on: feed {pk} isn't one of this wallet's off feeds."
        for pk in picked
        if pk not in off
    )
    if RENEW_AUTOMATION not in keys and not grant_is_current(
        get_grant_for_wallet(wallet),
    ):
        problems.append(
            "Turn feeds back on needs a working key: tick Reconnect automation too, "
            "or the feeds have no key to publish with.",
        )
    return problems


def create_request(
    *,
    wallet: str,
    actions: list[str],
    reason: str,
    staff_user_id: int | None,
    turn_on_pipeline_ids: list[int] | None = None,
) -> SupportRequest:
    """Make a request, emailing the owner once it commits."""
    keys, checks = validate_request(
        wallet=wallet,
        actions=actions,
        reason=reason,
        turn_on_pipeline_ids=turn_on_pipeline_ids,
    )
    retry_ids = (
        [run.pk for run in checks[RETRY_FAILED].extra.get("runs", [])]
        if RETRY_FAILED in keys
        else []
    )
    request = SupportRequest.objects.create(
        wallet_address=wallet.strip().lower(),
        actions=keys,
        retry_run_ids=retry_ids,
        turn_on_pipeline_ids=(
            sorted(set(turn_on_pipeline_ids or [])) if TURN_FEEDS_ON in keys else []
        ),
        reason=reason.strip(),
        staff_user_id=staff_user_id,
    )
    schedule_support_request_email(request)
    return request


def withdraw(request: SupportRequest) -> None:
    if request.is_open:
        request.withdrawn_at = timezone.now()
        request.save(update_fields=["withdrawn_at"])


def mark_seen(request: SupportRequest) -> None:
    if request.seen_at is None:
        request.seen_at = timezone.now()
        request.save(update_fields=["seen_at"])


def evaluate(request: SupportRequest) -> dict[str, Check]:
    """Each action's check now. Closes the request when every action is done."""
    checks = {
        key: _BY_KEY[key].check(request.wallet_address, request)
        for key in request.actions
        if key in _BY_KEY
    }
    if request.is_open and checks and all(check.done for check in checks.values()):
        request.done_at = timezone.now()
        request.failed_action = ""
        request.failure = ""
        request.save(update_fields=["done_at", "failed_action", "failure"])
    return checks


def report(request: SupportRequest, key: str, *, ok: bool, error: str = "") -> Check:
    """
    What the owner's press says happened to one action. A failure is recorded for
    staff; success is checked, never believed.
    """
    checks = evaluate(request)
    check = checks[key]
    if not ok and not check.done:
        request.failed_action = key
        request.failure = error.strip()[:1000] or "No message."
        request.failed_at = timezone.now()
        request.save(update_fields=["failed_action", "failure", "failed_at"])
    elif check.done and request.failed_action == key:
        request.failed_action = ""
        request.failure = ""
        request.save(update_fields=["failed_action", "failure"])
    return check


def status_label(request: SupportRequest) -> str:
    if request.withdrawn_at:
        return f"Withdrawn {request.withdrawn_at:%d %b %H:%M}"
    if request.done_at:
        return f"Done {request.done_at:%d %b %H:%M}"
    if request.failed_action:
        action = _BY_KEY.get(request.failed_action)
        label = action.staff_label if action else request.failed_action
        return f"Failed: {label}: {request.failure}"
    if request.seen_at:
        return f"Seen {request.seen_at:%d %b %H:%M}"
    return "Waiting"


def _count_words(text: str, n: int) -> str:
    return text.format(
        n=n,
        items="item" if n == 1 else "items",
        feeds="feed" if n == 1 else "feeds",
    )


def owner_words(action: Action, check: Check) -> dict[str, Any]:
    """What the owner reads for one action, with counts filled in."""
    runs = check.extra.get("runs", [])
    feeds = [feed for feed, _exposed in check.extra.get("feeds", [])]
    n = len(feeds) if action.key == TURN_FEEDS_ON else len(runs)
    sentence = (
        action.exposed_sentence
        if check.extra.get("exposed") and action.exposed_sentence
        else action.sentence
    )
    words: dict[str, Any] = {
        "key": action.key,
        "title": _count_words(action.title, n),
        "sentence": sentence,
        "verb": _count_words(action.verb, n),
        "doing": _count_words(action.doing, n),
        "finished": action.finished,
        "failed": action.failed,
        "done": check.done,
    }
    if action.key == RETRY_FAILED:
        words["titles"] = [
            run.item_title or run.item_key for run in runs[:TITLES_SHOWN]
        ]
        words["moreCount"] = max(0, n - TITLES_SHOWN)
        words["runs"] = [
            {"pipelineId": run.pipeline_id, "runId": run.pk} for run in runs
        ]
    if action.key == TURN_FEEDS_ON:
        words["feeds"] = [
            {"pipelineId": feed.pk, "name": feed_label(feed)} for feed in feeds
        ]
    return words


def _email_line(action: Action, check: Check) -> str:
    """An action as the email names it: the feeds it turns on, by name (0313)."""
    words = owner_words(action, check)
    if action.key == TURN_FEEDS_ON:
        return f"{words['title']}: {', '.join(f['name'] for f in words['feeds'])}"
    return words["title"]


def request_to_owner_dict(request: SupportRequest) -> dict[str, Any] | None:
    """The open request as the owner's app reads it, or None once nothing is left."""
    checks = evaluate(request)
    if not request.is_open:
        return None
    return {
        "id": request.pk,
        "createdAt": request.created_at.isoformat(),
        "seenAt": request.seen_at.isoformat() if request.seen_at else None,
        "actions": [
            owner_words(_BY_KEY[key], checks[key])
            for key in request.actions
            if key in checks
        ],
    }


# ---- the email ------------------------------------------------------------------


def schedule_support_request_email(request: SupportRequest) -> None:
    from permapress_api.auto_publish.tasks import (  # noqa: PLC0415
        send_support_request_email,
    )

    request_id = request.pk
    transaction.on_commit(
        lambda: send_support_request_email.delay(request_id=request_id),
    )


def support_request_email_context(
    request: SupportRequest,
    preference: NotificationPreference,
) -> dict[str, Any]:
    checks = evaluate(request)
    app = settings.AUTH_DOMAIN.rstrip("/")
    return {
        "asked_on": dateformat.format(request.created_at, "j M Y"),
        "actions": [
            _email_line(_BY_KEY[key], checks[key])
            for key in request.actions
            if key in checks and not checks[key].done
        ],
        "request_url": f"{app}/support-request",
        "unsubscribe_url": unsubscribe_url(preference),
    }


def send_support_request(request_id: int) -> bool:
    """Email the owner that a request is waiting. Returns whether one went out."""
    request = SupportRequest.objects.filter(pk=request_id).first()
    if request is None or not request.is_open or request.emailed_at is not None:
        return False
    if not is_enabled(request.wallet_address, SUPPORT_REQUESTS):
        return False

    from permapress_api.billing.services import customer_email  # noqa: PLC0415

    to = customer_email(request.wallet_address)
    if not to:
        logger.warning("Support request %s: no customer email, not sent", request.pk)
        return False
    preference = preference_for(request.wallet_address, SUPPORT_REQUESTS)
    context = support_request_email_context(request, preference)
    if not context["actions"]:
        return False
    message = EmailMultiAlternatives(
        subject="PermaPress support needs your OK",
        body=render_to_string("emails/support-request.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL or "webmaster@localhost",
        to=[to],
        reply_to=[settings.SUPPORT_INBOX_EMAIL]
        if settings.SUPPORT_INBOX_EMAIL
        else None,
        headers={
            "List-Unsubscribe": f"<{context['unsubscribe_url']}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
    )
    message.attach_alternative(
        render_to_string("emails/support-request.html", context),
        "text/html",
    )
    message.send(fail_silently=False)
    request.emailed_at = timezone.now()
    request.save(update_fields=["emailed_at"])
    return True
