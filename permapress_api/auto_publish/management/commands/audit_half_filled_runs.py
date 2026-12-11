"""List sealed feed runs whose bag lacked a required field (read-only).

Before derive / assemble ran server-side and map_run held incomplete items, a
pipeline could seal a post with no slug or no html. Those seals are permanent;
this lists them so their authors can be told.
"""

from __future__ import annotations

from django.core.management.base import BaseCommand

from permapress_api.auto_publish.constants import REQUIRED_POST_TARGETS
from permapress_api.auto_publish.models import FeedItemRun


def _empty(bag: dict, key: str) -> bool:
    value = bag.get(key)
    return value is None or (isinstance(value, str) and not value.strip())


class Command(BaseCommand):
    help = "List sealed feed runs that sealed without a title, slug or html."

    def handle(self, *args, **options) -> None:
        runs = FeedItemRun.objects.filter(
            status=FeedItemRun.Status.SEALED,
        ).select_related("pipeline")
        found = 0
        for run in runs.iterator():
            bag = run.property_bag if isinstance(run.property_bag, dict) else {}
            missing = [name for name in REQUIRED_POST_TARGETS if _empty(bag, name)]
            if not missing:
                continue
            found += 1
            self.stdout.write(
                f"run={run.id} pipeline={run.pipeline_id} "
                f"wallet={run.pipeline.wallet_address} seed={run.seed_uid} "
                f"missing={','.join(missing)} title={run.item_title!r}",
            )
        style = self.style.WARNING if found else self.style.SUCCESS
        self.stdout.write(style(f"{found} sealed run(s) missing a required field."))
