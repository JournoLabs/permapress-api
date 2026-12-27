"""Register the sweep of stranded runs in django-celery-beat (idempotent)."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django_celery_beat.models import IntervalSchedule
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.run_sweep import SWEEP_MINUTES
from permapress_api.auto_publish.run_sweep import SWEEP_TASK_NAME


class Command(BaseCommand):
    help = (
        f"Ensure PeriodicTask sweep_stalled_runs runs every {SWEEP_MINUTES} minute(s) "
        "(django-celery-beat DatabaseScheduler)."
    )

    def handle(self, *args, **options) -> None:
        schedule, _ = IntervalSchedule.objects.get_or_create(
            every=SWEEP_MINUTES,
            period=IntervalSchedule.MINUTES,
        )
        task, created = PeriodicTask.objects.update_or_create(
            name=SWEEP_TASK_NAME,
            defaults={
                "interval": schedule,
                "task": "permapress_api.auto_publish.tasks.sweep_stalled_runs",
                "enabled": True,
                # Sweeps queued while no worker ran would only repeat each other.
                "expire_seconds": SWEEP_MINUTES * 60,
            },
        )
        verb = "Created" if created else "Updated"
        self.stdout.write(self.style.SUCCESS(f"{verb} PeriodicTask id={task.id}"))
