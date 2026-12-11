"""Print a pipeline's runs; with --follow, re-print when they change."""

from __future__ import annotations

import time

from django.core.management.base import BaseCommand
from django.core.management.base import CommandError

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline

FOLLOW_SECONDS = 2.0
RUN_LIMIT = 20


class Command(BaseCommand):
    help = "Show a feed pipeline's state and latest runs."

    def add_arguments(self, parser) -> None:
        parser.add_argument("pipeline_id", type=int)
        parser.add_argument("--follow", action="store_true")

    def _snapshot(self, pipeline_id: int) -> str:
        try:
            pipeline = FeedPipeline.objects.get(pk=pipeline_id)
        except FeedPipeline.DoesNotExist as exc:
            msg = f"No pipeline {pipeline_id}."
            raise CommandError(msg) from exc
        state = "on" if pipeline.enabled else "off"
        lines = [
            (
                f"Pipeline {pipeline.id} · {state} · chain {pipeline.chain_id} · "
                f"{pipeline.feed_url}"
            ),
            (
                f"  on since {pipeline.connected_at or '—'} · last polled "
                f"{pipeline.last_polled_at or '—'} · "
                f"{len(pipeline.baseline_item_keys or [])} items in the feed at Turn on"
            ),
        ]
        if pipeline.last_error:
            lines.append(f"  last error: {pipeline.last_error}")
        runs = FeedItemRun.objects.filter(pipeline=pipeline).exclude(
            status=FeedItemRun.Status.TESTED,
        )[:RUN_LIMIT]
        if not runs:
            lines.append("  no runs")
        for run in runs:
            line = f"  run {run.id}  {run.status:<16} {run.item_title}"
            if run.seed_uid:
                line += f"  seed {run.seed_uid}"
            if run.error:
                line += f"  — {run.error[:160]}"
            lines.append(line)
        return "\n".join(lines)

    def handle(self, *args, **options) -> None:
        pipeline_id = options["pipeline_id"]
        last = ""
        while True:
            snapshot = self._snapshot(pipeline_id)
            if snapshot != last:
                if last:
                    self.stdout.write("")
                self.stdout.write(time.strftime("%H:%M:%S"))
                self.stdout.write(snapshot)
                last = snapshot
            if not options["follow"]:
                return
            try:
                time.sleep(FOLLOW_SECONDS)
            except KeyboardInterrupt:
                return
