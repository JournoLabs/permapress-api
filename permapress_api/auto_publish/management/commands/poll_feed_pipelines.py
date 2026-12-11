"""Poll feed pipelines now instead of waiting for beat (local Auto-publish testing)."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import current_chain_id
from permapress_api.auto_publish.services import poll_pipeline


class Command(BaseCommand):
    help = (
        "Run poll_pipeline synchronously for every enabled pipeline, or one by id. "
        "Map and publish still go through Celery, as in production."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("pipeline_id", nargs="?", type=int)

    def handle(self, *args, **options) -> None:
        pipeline_id = options.get("pipeline_id")
        if pipeline_id is None:
            pipelines = list(FeedPipeline.objects.on_this_chain().filter(enabled=True))
            if not pipelines:
                self.stdout.write("No pipeline is on.")
        else:
            try:
                pipelines = [FeedPipeline.objects.on_this_chain().get(pk=pipeline_id)]
            except FeedPipeline.DoesNotExist as exc:
                msg = f"No pipeline {pipeline_id} on chain {current_chain_id()}."
                raise CommandError(msg) from exc

        for pipeline in pipelines:
            label = f"Pipeline {pipeline.id} ({pipeline.feed_url})"
            if not pipeline.enabled:
                self.stdout.write(f"{label}: off, not polled.")
                continue
            before = set(
                FeedItemRun.objects.filter(pipeline=pipeline).values_list(
                    "id",
                    flat=True,
                ),
            )
            try:
                created = poll_pipeline(pipeline)
            except Exception as exc:  # noqa: BLE001
                self.stdout.write(self.style.ERROR(f"{label}: {exc}"))
                continue
            if pipeline.last_error:
                self.stdout.write(self.style.WARNING(f"{label}: {pipeline.last_error}"))
                continue
            self.stdout.write(f"{label}: {created} new.")
            for run in FeedItemRun.objects.filter(pipeline=pipeline).exclude(
                id__in=before,
            ):
                self.stdout.write(f"  run {run.id}  {run.item_title}  [{run.status}]")
