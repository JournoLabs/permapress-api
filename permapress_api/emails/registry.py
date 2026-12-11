"""Catalog of email templates for the staff gallery and send helpers."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class EmailTemplateSpec:
    """One sendable / previewable email template."""

    slug: str
    title: str
    description: str
    html_template: str
    text_template: str | None
    fixture_context: dict[str, Any]


# Sample values for staff gallery previews (not production sends).
_BETA_INVITE_FIXTURES: dict[str, Any] = {
    "code": "AB12CD34",
    "deep_link": "https://app.permapress.xyz/?invite=AB12CD34",
    "label": "Staff preview",
    "email": "preview@example.com",
}

_PREMIUM_ENDED_FIXTURES: dict[str, Any] = {
    "ended_on": "24 Oct 2026",
    "count_phrase": "14 Auto-publish feeds",
    "feeds": [
        "Saltline Press · saltline.press/rss",
        "Harbour Notes · harbournotes.example/feed",
        "The Ferry Line · ferryline.example/feed",
    ],
    "more_count": 11,
    "auto_publish_url": "https://app.permapress.xyz/auto-publish",
}

_SUPPORT_CHANGED_FIXTURES: dict[str, Any] = {
    "name": "Saltline Press",
    "feed": "Saltline Press · saltline.press/rss",
    "changed_on": "24 Oct 2026",
    "changed_at": "14:38",
    "changes": ["The map", "When"],
    "state_sentence": "It's still on.",
    "pipeline_url": "https://app.permapress.xyz/auto-publish/12",
    "unsubscribe_url": "https://api.permapress.xyz/notifications/off/sample-token",
}

_SUPPORT_REQUEST_FIXTURES: dict[str, Any] = {
    "asked_on": "30 Oct 2026",
    "actions": ["Reconnect automation", "Try 3 failed items again"],
    "request_url": "https://app.permapress.xyz/support-request",
    "unsubscribe_url": "https://api.permapress.xyz/notifications/off/sample-token",
}

EMAIL_TEMPLATES: tuple[EmailTemplateSpec, ...] = (
    EmailTemplateSpec(
        slug="beta-invite",
        title="Private beta invite",
        description=(
            "Invite code + deep link sent when a beta invite is created or emailed."
        ),
        html_template="emails/beta-invite.html",
        text_template="emails/beta-invite.txt",
        fixture_context=_BETA_INVITE_FIXTURES,
    ),
    EmailTemplateSpec(
        slug="premium-ended",
        title="Premium ended",
        description=(
            "Sent once when a subscription ends and its Auto-publish feeds are "
            "turned off (0222). Names up to five feeds."
        ),
        html_template="emails/premium-ended.html",
        text_template="emails/premium-ended.txt",
        fixture_context=_PREMIUM_ENDED_FIXTURES,
    ),
    EmailTemplateSpec(
        slug="support-changed",
        title="Support changed your Auto-publish",
        description=(
            "One email per batch of PermaPress support's changes to a pipeline, "
            "15 minutes after the last (0221). Switchable; links to its "
            "unsubscribe page (0223)."
        ),
        html_template="emails/support-changed.html",
        text_template="emails/support-changed.txt",
        fixture_context=_SUPPORT_CHANGED_FIXTURES,
    ),
    EmailTemplateSpec(
        slug="support-request",
        title="Support needs your OK",
        description=(
            "Sent once when staff open a support request (0261). Names the actions "
            "and links to the app; never carries the staff reason. Switchable; links "
            "to its unsubscribe page (0223)."
        ),
        html_template="emails/support-request.html",
        text_template="emails/support-request.txt",
        fixture_context=_SUPPORT_REQUEST_FIXTURES,
    ),
    EmailTemplateSpec(
        slug="component-kit",
        title="Component kit",
        description=(
            "Reference sheet, not a sendable message. Shows every Press* "
            "component on the Imprint tokens so drift is visible here first."
        ),
        html_template="emails/component-kit.html",
        text_template=None,
        fixture_context={},
    ),
)


def get_template(slug: str) -> EmailTemplateSpec | None:
    for spec in EMAIL_TEMPLATES:
        if spec.slug == slug:
            return spec
    return None
