"""Remove the app's pre-rename `feeds` tables and bookkeeping (one-off, idempotent).

The app was relabelled `feeds` -> `auto_publish` with a fresh 0001_initial
(permapress 0157). Its records were disposable, so nothing is copied: `migrate`
creates the `auto_publish_*` tables and this drops the old ones. Back up first; the
last `feeds` code is git tag `pre-auto-publish-relabel`. Delete this command once
every database has run it.
"""

from __future__ import annotations

from django.contrib.contenttypes.models import ContentType
from django.core.management.base import BaseCommand
from django.db import connection
from django.db import transaction
from django_celery_beat.models import PeriodicTask

LEGACY_LABEL = "feeds"
LEGACY_TABLES = (
    "feeds_feeditemrun",
    "feeds_feedpipeline",
    "feeds_publishautomationgrant",
)
LEGACY_TASK_PREFIX = "permapress_api.feeds.tasks."
TASK_PREFIX = "permapress_api.auto_publish.tasks."


class Command(BaseCommand):
    help = "Drop the pre-rename `feeds` tables, migration rows and content types."

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--yes",
            action="store_true",
            help="Actually drop. Without it, only report what would go.",
        )

    def handle(self, *args, **options) -> None:
        existing = set(connection.introspection.table_names())
        tables = [t for t in LEGACY_TABLES if t in existing]
        content_types = ContentType.objects.filter(app_label=LEGACY_LABEL)
        tasks = PeriodicTask.objects.filter(task__startswith=LEGACY_TASK_PREFIX)
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT count(*) FROM django_migrations WHERE app = %s",
                [LEGACY_LABEL],
            )
            (migration_rows,) = cursor.fetchone()

        self.stdout.write(f"Tables: {', '.join(tables) or 'none'}")
        self.stdout.write(f"django_migrations rows: {migration_rows}")
        self.stdout.write(f"Content types: {content_types.count()}")
        self.stdout.write(f"Periodic tasks to re-point: {tasks.count()}")
        if not options["yes"]:
            self.stdout.write("Dry run. Pass --yes to drop.")
            return

        with transaction.atomic():
            with connection.cursor() as cursor:
                for table in tables:
                    cursor.execute(
                        f"DROP TABLE {connection.ops.quote_name(table)} CASCADE",
                    )
                cursor.execute(
                    "DELETE FROM django_migrations WHERE app = %s",
                    [LEGACY_LABEL],
                )
            # Cascades to auth permissions and admin log entries for these models.
            content_types.delete()
            for task in tasks:
                task.task = TASK_PREFIX + task.task.removeprefix(LEGACY_TASK_PREFIX)
                task.save(update_fields=["task"])
        self.stdout.write(self.style.SUCCESS("Dropped the legacy `feeds` app."))
