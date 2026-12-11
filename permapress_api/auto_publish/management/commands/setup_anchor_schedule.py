"""Register the preserved-copy sweep in django-celery-beat (idempotent)."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django_celery_beat.models import IntervalSchedule
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_MINUTES
from permapress_api.auto_publish.anchors import ANCHOR_SWEEP_TASK_NAME


class Command(BaseCommand):
    help = (
        f"Ensure PeriodicTask sweep_anchors runs every {ANCHOR_SWEEP_MINUTES} minutes "
        "(django-celery-beat DatabaseScheduler)."
    )

    def handle(self, *args, **options) -> None:
        schedule, _ = IntervalSchedule.objects.get_or_create(
            every=ANCHOR_SWEEP_MINUTES,
            period=IntervalSchedule.MINUTES,
        )
        task, created = PeriodicTask.objects.update_or_create(
            name=ANCHOR_SWEEP_TASK_NAME,
            defaults={
                "interval": schedule,
                "task": "permapress_api.auto_publish.tasks.sweep_anchors",
                "enabled": True,
            },
        )
        verb = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{verb} PeriodicTask id={task.id}"))
