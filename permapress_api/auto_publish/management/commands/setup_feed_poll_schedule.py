"""Register periodic poll task in django-celery-beat (idempotent)."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django_celery_beat.models import IntervalSchedule
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.services import POLL_TASK_NAME


class Command(BaseCommand):
    help = (
        "Ensure PeriodicTask poll_all_feed_pipelines runs every 10 minutes "
        "(django-celery-beat DatabaseScheduler)."
    )

    def handle(self, *args, **options) -> None:
        schedule, _ = IntervalSchedule.objects.get_or_create(
            every=10,
            period=IntervalSchedule.MINUTES,
        )
        task, created = PeriodicTask.objects.update_or_create(
            name=POLL_TASK_NAME,
            defaults={
                "interval": schedule,
                "task": "permapress_api.auto_publish.tasks.poll_all_feed_pipelines",
                "enabled": True,
            },
        )
        verb = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{verb} PeriodicTask id={task.id}"))
