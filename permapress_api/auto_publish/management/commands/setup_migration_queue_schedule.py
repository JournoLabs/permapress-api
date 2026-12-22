"""Register the Re-publish queue's tick in django-celery-beat (idempotent)."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django_celery_beat.models import IntervalSchedule
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.site_migration.ticker import MIGRATION_QUEUE_TASK_NAME
from permapress_api.auto_publish.site_migration.ticker import TICK_SECONDS


class Command(BaseCommand):
    help = (
        f"Ensure PeriodicTask feed_migration_queue runs every {TICK_SECONDS} seconds "
        "(django-celery-beat DatabaseScheduler)."
    )

    def handle(self, *args, **options) -> None:
        schedule, _ = IntervalSchedule.objects.get_or_create(
            every=TICK_SECONDS,
            period=IntervalSchedule.SECONDS,
        )
        task, created = PeriodicTask.objects.update_or_create(
            name=MIGRATION_QUEUE_TASK_NAME,
            defaults={
                "interval": schedule,
                "task": "permapress_api.auto_publish.tasks.feed_migration_queue",
                "enabled": True,
            },
        )
        verb = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{verb} PeriodicTask id={task.id}"))
