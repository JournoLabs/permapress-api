"""
Owner notifications (0221, 0223): which emails a wallet gets, the link that turns
each one off, and the support-changes email, one per pipeline per batch of edits.
"""

from __future__ import annotations

import logging
import secrets
from typing import Any

from django.conf import settings
from django.core.mail import EmailMultiAlternatives
from django.core.mail import send_mail
from django.db import IntegrityError
from django.db import transaction
from django.template.loader import render_to_string
from django.utils import dateformat
from django.utils import timezone

from permapress_api.auto_publish import feed_links
from permapress_api.auto_publish.models import FeedLink
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import FeedPipelineChange
from permapress_api.auto_publish.models import Migration
from permapress_api.auto_publish.models import NotificationPreference
from permapress_api.auto_publish.services import feed_label

logger = logging.getLogger(__name__)

SUPPORT_CHANGES = NotificationPreference.Kind.SUPPORT_CHANGES
SUPPORT_REQUESTS = NotificationPreference.Kind.SUPPORT_REQUESTS
REPUBLISH = NotificationPreference.Kind.REPUBLISH
FEED_LINK = NotificationPreference.Kind.FEED_LINK

# What each field is called in the email, once per batch, in the order a support
# write records them (support.TRACKED_FIELDS). `enabled` is the state sentence.
CHANGE_LABELS: tuple[tuple[tuple[str, ...], str], ...] = (
    (("created",), "Set it up"),
    (("publication_seed_uid", "publication_name"), "The publication"),
    (("feed_url",), "The feed"),
    (("mapping_document",), "The map"),
    (("publish_when",), "When"),
    (
        ("unassigned_author", "unassigned_author_ref", "unassigned_author_name"),
        "What happens to a name nobody assigned",
    ),
    (("on_item_change",), "When an item changes in the feed"),
    (("retried",), "Tried failed or held items again"),
    (("published_update",), "Published a change from the feed"),
)


# ---- preferences -----------------------------------------------------------------


def preference_for(wallet: str, kind: str) -> NotificationPreference:
    """The wallet's row for this kind, made with its token the first time (0223)."""
    wallet = wallet.lower()
    existing = NotificationPreference.objects.filter(
        wallet_address=wallet,
        kind=kind,
    ).first()
    if existing is not None:
        return existing
    try:
        return NotificationPreference.objects.create(
            wallet_address=wallet,
            kind=kind,
            unsubscribe_token=secrets.token_urlsafe(32),
        )
    except IntegrityError:
        # Another request made it first.
        return NotificationPreference.objects.get(wallet_address=wallet, kind=kind)


def is_enabled(wallet: str, kind: str) -> bool:
    """No row means the default, which is on (0221)."""
    row = NotificationPreference.objects.filter(
        wallet_address=wallet.lower(),
        kind=kind,
    ).first()
    return True if row is None else row.enabled


def unsubscribe_url(preference: NotificationPreference) -> str:
    base = settings.API_PUBLIC_URL.rstrip("/")
    return f"{base}/notifications/off/{preference.unsubscribe_token}"


def preferences_to_dict(wallet: str) -> dict[str, bool]:
    return {
        "supportChanges": is_enabled(wallet, SUPPORT_CHANGES),
        "supportRequests": is_enabled(wallet, SUPPORT_REQUESTS),
        "republish": is_enabled(wallet, REPUBLISH),
        "feedLink": is_enabled(wallet, FEED_LINK),
    }


def set_preference(wallet: str, kind: str, *, enabled: bool) -> NotificationPreference:
    preference = preference_for(wallet, kind)
    if preference.enabled != enabled:
        preference.enabled = enabled
        preference.save(update_fields=["enabled", "updated_at"])
    return preference


# ---- the support-changes email ---------------------------------------------------


def schedule_support_changes_email(change: FeedPipelineChange) -> None:
    """
    Email the owner about support's changes to this pipeline once support has
    stopped for a while (0221). Each change schedules a send; only the newest one's
    send goes out, so a session of edits is one email.
    """
    from permapress_api.auto_publish.tasks import send_support_changes_email  # noqa: PLC0415

    delay = int(settings.SUPPORT_CHANGES_EMAIL_DELAY_SECONDS)
    pipeline_id, change_id = change.pipeline_id, change.pk
    transaction.on_commit(
        lambda: send_support_changes_email.apply_async(
            kwargs={"pipeline_id": pipeline_id, "change_id": change_id},
            countdown=delay,
        ),
    )


def _pending_support_changes(pipeline: FeedPipeline) -> list[FeedPipelineChange]:
    return list(
        FeedPipelineChange.objects.filter(
            pipeline=pipeline,
            actor=FeedPipelineChange.Actor.SUPPORT,
            emailed_at__isnull=True,
        ).order_by("created_at", "pk"),
    )


def change_lines(changes: list[FeedPipelineChange]) -> list[str]:
    changed = {field for change in changes for field in change.fields}
    lines: list[str] = []
    for fields, label in CHANGE_LABELS:
        if changed.intersection(fields):
            lines.append(label)
    return lines


def state_sentence(pipeline: FeedPipeline, changes: list[FeedPipelineChange]) -> str:
    turned = any("enabled" in change.fields for change in changes)
    if pipeline.enabled:
        return (
            "Support turned it on. New items in the feed are published after the next "
            "check."
            if turned
            else "It's still on."
        )
    return (
        "Support turned it off. Items that arrive while it's off aren't published."
        if turned
        else "It's off."
    )


def support_changes_email_context(
    pipeline: FeedPipeline,
    changes: list[FeedPipelineChange],
    preference: NotificationPreference,
) -> dict[str, Any]:
    last = changes[-1].created_at
    name = pipeline.publication_name.strip() or feed_label(pipeline)
    app = settings.AUTH_DOMAIN.rstrip("/")
    return {
        "name": name,
        "feed": feed_label(pipeline),
        "changed_on": dateformat.format(last, "j M Y"),
        "changed_at": dateformat.format(last, "H:i"),
        "changes": change_lines(changes),
        "state_sentence": state_sentence(pipeline, changes),
        "pipeline_url": f"{app}/auto-publish/{pipeline.pk}",
        "unsubscribe_url": unsubscribe_url(preference),
    }


def send_support_changes(pipeline_id: int, change_id: int) -> bool:
    """
    Send the batch if `change_id` is still support's newest change to the pipeline;
    a newer change has its own send coming. Returns whether an email went out.
    """
    pipeline = FeedPipeline.objects.filter(pk=pipeline_id).first()
    if pipeline is None:
        return False
    newest = (
        FeedPipelineChange.objects.filter(
            pipeline=pipeline,
            actor=FeedPipelineChange.Actor.SUPPORT,
        )
        .order_by("-created_at", "-pk")
        .values_list("pk", flat=True)
        .first()
    )
    if newest != change_id:
        return False
    changes = _pending_support_changes(pipeline)
    if not changes:
        return False
    now = timezone.now()
    ids = [change.pk for change in changes]
    if not is_enabled(pipeline.wallet_address, SUPPORT_CHANGES):
        # Turned off: these are settled, not owed, so a later turn-on doesn't send them.
        FeedPipelineChange.objects.filter(pk__in=ids).update(emailed_at=now)
        return False

    from permapress_api.billing.services import customer_email  # noqa: PLC0415

    to = customer_email(pipeline.wallet_address)
    if not to:
        logger.warning(
            "Support changed pipeline %s: no customer email, not sent",
            pipeline.pk,
        )
        return False
    preference = preference_for(pipeline.wallet_address, SUPPORT_CHANGES)
    context = support_changes_email_context(pipeline, changes, preference)
    message = EmailMultiAlternatives(
        subject=f"PermaPress support changed {context['name']}",
        body=render_to_string("emails/support-changed.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL or "webmaster@localhost",
        to=[to],
        reply_to=[settings.SUPPORT_INBOX_EMAIL]
        if settings.SUPPORT_INBOX_EMAIL
        else None,
        headers={
            # The mail client's own Unsubscribe POSTs here (RFC 8058, 0223).
            "List-Unsubscribe": f"<{context['unsubscribe_url']}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
    )
    message.attach_alternative(
        render_to_string("emails/support-changed.html", context),
        "text/html",
    )
    message.send(fail_silently=False)
    FeedPipelineChange.objects.filter(pk__in=ids).update(emailed_at=now)
    return True


def _send_switchable(to: str, template: str, context: dict[str, Any]) -> None:
    """Send ``context["subject"]`` from emails/<template>, with the mail client's own
    Unsubscribe (RFC 8058, 0223)."""
    message = EmailMultiAlternatives(
        subject=context["subject"],
        body=render_to_string(f"emails/{template}.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL or "webmaster@localhost",
        to=[to],
        headers={
            "List-Unsubscribe": f"<{context['unsubscribe_url']}>",
            "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
        },
    )
    message.attach_alternative(
        render_to_string(f"emails/{template}.html", context),
        "text/html",
    )
    message.send(fail_silently=False)


# ---- the Re-publish emails ---------------------------------------------------------


def _plural(n: int, one: str, many: str) -> str:
    return one if n == 1 else many


def republish_email_context(
    migration: Migration,
    kind: str,
    preference: NotificationPreference,
) -> dict[str, Any]:
    """The subject and sentences of a Re-publish email: finished, or paused (key)."""
    from permapress_api.auto_publish.site_migration.approval import publication_label  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.urls import site_label  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.views import progress  # noqa: PLC0415

    site = site_label(migration.scope)
    counts = progress(migration)
    published = counts["published"]
    if kind == "finished":
        subject = f"Re-publish from {site} finished"
        posts = f"{published} {_plural(published, 'post', 'posts')}"
        verb = _plural(published, "is", "are")
        sentences = [f"{posts} from {site} {verb} on {publication_label(migration)}."]
        already = counts["alreadyPublished"]
        if already:
            was = _plural(already, "was", "were")
            sentences.append(f"{already} {was} already published.")
        elsewhere = counts["waitingElsewhere"]
        if elsewhere:
            are = _plural(elsewhere, "is", "are")
            sentences.append(
                f"{elsewhere} {are} waiting on another run for the same post.",
            )
        didnt = counts["didntPublish"] + counts["waitingForYou"]
        if didnt:
            waiting = _plural(didnt, "It's", "They're")
            sentences.append(
                f"{didnt} didn't publish. {waiting} waiting for you on the "
                "Re-publish tab.",
            )
    else:
        subject = f"Re-publish from {site} paused"
        sentences = [
            (
                f"The Auto-publish key isn't active, so the Re-publish from {site} "
                f"stopped after {published} of {migration.approved_count} posts."
            ),
            "Set the key up again, then resume. Nothing else publishes until you do.",
        ]
    app = settings.AUTH_DOMAIN.rstrip("/")
    return {
        "subject": subject,
        "site": site,
        "sentences": sentences,
        "pipeline_url": f"{app}/auto-publish/{migration.pipeline_id}",
        "unsubscribe_url": unsubscribe_url(preference),
    }


REPUBLISH_KINDS = ("finished", "paused")


def send_republish(migration_id: int, kind: str) -> bool:
    """Email the owner that a Re-publish finished or paused for its key. Whether
    an email went out: never with the preference off or no customer address."""
    if kind not in REPUBLISH_KINDS:
        return False
    migration = (
        Migration.objects.select_related("pipeline").filter(pk=migration_id).first()
    )
    if migration is None or migration.pipeline_id is None:
        return False
    wallet = migration.wallet_address
    if not is_enabled(wallet, REPUBLISH):
        return False
    from permapress_api.billing.services import customer_email  # noqa: PLC0415

    to = customer_email(wallet)
    if not to:
        logger.warning(
            "Re-publish %s %s: no customer email, not sent",
            migration_id,
            kind,
        )
        return False
    preference = preference_for(wallet, REPUBLISH)
    context = republish_email_context(migration, kind, preference)
    _send_switchable(to, f"republish-{kind}", context)
    return True


def schedule_republish_email(migration_id: int, kind: str) -> None:
    from permapress_api.auto_publish.tasks import send_republish_email  # noqa: PLC0415

    transaction.on_commit(
        lambda: send_republish_email.delay(migration_id=migration_id, kind=kind),
    )


# ---- the link-back emails (0345) -----------------------------------------------------


def feed_link_held_context(
    link: FeedLink,
    pipeline: FeedPipeline,
    preference: NotificationPreference,
) -> dict[str, Any] | None:
    """What the held email says, or None when the link has passed since."""
    held = feed_links.hold_sentence(link, timezone.now())
    if not held:
        return None
    if link.state == FeedLink.State.NOT_FOUND:
        verb = "Put the link back" if link.passed_at else "Add the link"
        sentences = [
            f"{held} Items in this feed wait until it does, and none is missed.",
            f"{verb}, then try the held items again in PermaPress.",
        ]
    else:
        sentences = [
            f"{held} Items in this feed wait, and none is missed.",
            "Once PermaPress can read the site, try the held items again.",
        ]
    site = feed_links.label(link)
    app = settings.AUTH_DOMAIN.rstrip("/")
    return {
        "subject": f"Items from {site} are held",
        "site": site,
        "sentences": sentences,
        "pipeline_url": f"{app}/auto-publish/{pipeline.pk}",
        "unsubscribe_url": unsubscribe_url(preference),
    }


def send_feed_link_held(link_id: int, pipeline_id: int) -> bool:
    """Tell the owner items are held for the link. Whether an email went out: never
    with the preference off or no customer address."""
    link = FeedLink.objects.filter(pk=link_id).first()
    pipeline = FeedPipeline.objects.filter(pk=pipeline_id).first()
    if link is None or pipeline is None:
        return False
    wallet = link.wallet_address
    if not is_enabled(wallet, FEED_LINK):
        return False
    from permapress_api.billing.services import customer_email  # noqa: PLC0415

    to = customer_email(wallet)
    if not to:
        logger.warning("Feed link %s held: no customer email, not sent", link_id)
        return False
    context = feed_link_held_context(link, pipeline, preference_for(wallet, FEED_LINK))
    if context is None:
        return False
    _send_switchable(to, "feed-link-held", context)
    return True


def feed_link_needed_context(pipelines: list[FeedPipeline]) -> dict[str, Any]:
    by = min(p.link_required_from for p in pipelines if p.link_required_from)
    date = dateformat.format(by, "j M Y")
    these = _plural(len(pipelines), "this feed", "these feeds")
    return {
        "subject": f"Link your site to PermaPress by {date}",
        "date": date,
        "these": these,
        "feeds": [feed_label(p) for p in pipelines],
        "auto_publish_url": f"{settings.AUTH_DOMAIN.rstrip('/')}/auto-publish",
    }


def send_feed_link_needed(wallet: str, pipeline_ids: list[int]) -> bool:
    """Tell the owner of feeds that were already on that they need the link, and by
    when. Sent once for a feed, whatever the preferences say. One that couldn't be sent
    is owed again, and the next poll cycle queues it."""
    untold = FeedPipeline.objects.filter(
        link_required_from__isnull=False,
        link_notice_sent_at__isnull=True,
    )
    now = timezone.now()
    # Claimed one at a time, so two messages for the same feeds send one email.
    mine = [
        pk
        for pk in pipeline_ids
        if untold.filter(pk=pk).update(link_notice_sent_at=now)
    ]
    if not mine:
        return False
    try:
        return _send_needed(wallet, mine)
    except Exception:
        FeedPipeline.objects.filter(pk__in=mine).update(link_notice_sent_at=None)
        raise


def _send_needed(wallet: str, pipeline_ids: list[int]) -> bool:
    pipelines = list(FeedPipeline.objects.filter(pk__in=pipeline_ids).order_by("pk"))
    from permapress_api.billing.services import customer_email  # noqa: PLC0415

    to = customer_email(wallet, strict=True)
    if not to:
        logger.warning("Feeds of %s need a link: no customer email, not sent", wallet)
        return False
    context = feed_link_needed_context(pipelines)
    send_mail(
        subject=context["subject"],
        message=render_to_string("emails/feed-link-needed.txt", context),
        from_email=settings.DEFAULT_FROM_EMAIL or "webmaster@localhost",
        recipient_list=[to],
        html_message=render_to_string("emails/feed-link-needed.html", context),
        fail_silently=False,
    )
    return True
