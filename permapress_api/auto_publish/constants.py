"""Shared Post map targets for feed pipelines."""

from __future__ import annotations

from typing import Any

from django.conf import settings

# Mirrors packages/app/src/helpers/postFeedMapTargets.ts
POST_FEED_MAP_TARGETS: list[dict[str, Any]] = [
    {"name": "title", "dataType": "Text", "required": True},
    {"name": "slug", "dataType": "String", "required": True},
    {"name": "summary", "dataType": "Text"},
    {"name": "html", "dataType": "Html", "required": True},
    {"name": "featureImage", "dataType": "Image"},
    {"name": "audio", "dataType": "File"},
    {"name": "video", "dataType": "File"},
    {"name": "importUrl", "dataType": "String"},
    {"name": "datePublished", "dataType": "String"},
    {
        "name": "authors",
        "dataType": "List",
        "refValueType": "Relation",
        "ref": "Identity",
    },
]

REQUIRED_POST_TARGETS: tuple[str, ...] = tuple(
    t["name"] for t in POST_FEED_MAP_TARGETS if t.get("required")
)

# FeedPipeline.off_reason when Premium ending turned it off (0222).
OFF_PREMIUM_ENDED = "premium_ended"
# FeedPipeline.off_reason when the server stopped using the wallet's key (0301, 0313).
OFF_KEY_EXPOSED = "key_exposed"

# A publish or anchor waits on feed-publish for up to FEED_PUBLISH_TIMEOUT_SECONDS. Its
# task's soft limit comes 30 s later, so the task can record the outcome, and the hard
# limit 30 s after that. The global 60 s soft limit would kill it first and leave the
# sidecar publishing unobserved.
PUBLISH_TIMEOUT_SECONDS = int(settings.FEED_PUBLISH_TIMEOUT_SECONDS)
PUBLISH_TASK_SOFT_LIMIT = PUBLISH_TIMEOUT_SECONDS + 30
PUBLISH_TASK_HARD_LIMIT = PUBLISH_TIMEOUT_SECONDS + 60

# A run whose property bag is over this many bytes as JSON is large (FeedItemRun.large).
LARGE_BAG_BYTES = 4 * 1024 * 1024
