"""A Re-publish's state: pause, resume and cancel."""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from permapress_api.auto_publish.models import FeedPipeline
from permapress_api.auto_publish.models import Migration


def pause(migration: Migration, reason: str) -> bool:
    """Pause a running Re-publish; True when this call paused it.

    A conditional update, so two callers (a map save and the ticker, say) can't
    both count the pause. The post publishing now finishes; nothing new starts.
    """
    now = timezone.now()
    paused = Migration.objects.filter(
        pk=migration.pk,
        status=Migration.Status.RUNNING,
    ).update(
        status=Migration.Status.PAUSED,
        paused_reason=reason,
        paused_at=now,
        updated_at=now,
    )
    if paused:
        migration.status = Migration.Status.PAUSED
        migration.paused_reason = reason
        migration.paused_at = now
    return bool(paused)


def pause_on_pipeline(pipeline: FeedPipeline, reason: str) -> list[int]:
    """Pause every running Re-publish on the pipeline, on this chain."""
    running = (
        Migration.objects.on_this_chain()
        .filter(pipeline=pipeline, status=Migration.Status.RUNNING)
        .order_by("pk")
    )
    return [m.pk for m in running if pause(m, reason)]


class MigrationRefusedError(Exception):
    """A pause, resume or cancel that can't happen now; ``message`` is the sentence."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


ENDED = (
    Migration.Status.DONE,
    Migration.Status.CANCELLED,
    Migration.Status.FAILED,
)


def _locked(migration: Migration) -> Migration:
    return (
        Migration.objects.select_for_update()
        .select_related("pipeline")
        .get(pk=migration.pk)
    )


def author_pause(migration: Migration) -> None:
    if not pause(migration, Migration.PausedReason.AUTHOR):
        msg = "Only a Re-publish that is publishing can be paused."
        raise MigrationRefusedError(code="not_running", message=msg)


def _map_changed_since(migration: Migration) -> bool:
    pipeline = migration.pipeline
    changed = pipeline.mapping_updated_at if pipeline else None
    if migration.paused_reason == Migration.PausedReason.MAP_CHANGED:
        return True
    return bool(changed and migration.paused_at and changed > migration.paused_at)


def resume(migration: Migration) -> None:
    """Back to ``running``; a map change needs a test first, a key an active grant."""
    from permapress_api.auto_publish.grants import get_grant_for_wallet  # noqa: PLC0415
    from permapress_api.auto_publish.grants import is_grant_active  # noqa: PLC0415
    from permapress_api.auto_publish.site_migration.trial import tested_since_map_change  # noqa: PLC0415

    with transaction.atomic():
        m = _locked(migration)
        if m.status != Migration.Status.PAUSED:
            msg = "Only a paused Re-publish can be resumed."
            raise MigrationRefusedError(code="not_paused", message=msg)
        if _map_changed_since(m) and not tested_since_map_change(m):
            msg = "Your map changed. Test a post, then resume."
            raise MigrationRefusedError(code="needs_test", message=msg)
        if not is_grant_active(get_grant_for_wallet(m.wallet_address)):
            msg = (
                "Auto-publish's publishing key isn't active. Set it up again, "
                "then resume."
            )
            raise MigrationRefusedError(code="grant_inactive", message=msg)
        m.status = Migration.Status.RUNNING
        m.paused_reason = ""
        m.paused_at = None
        m.save(update_fields=["status", "paused_reason", "paused_at", "updated_at"])
    migration.refresh_from_db()


def cancel(migration: Migration) -> None:
    """Stop for good. A post already publishing finishes; nothing else starts."""
    with transaction.atomic():
        m = _locked(migration)
        if m.status in ENDED:
            msg = "This Re-publish has already ended."
            raise MigrationRefusedError(code="ended", message=msg)
        m.status = Migration.Status.CANCELLED
        m.cancelled_at = timezone.now()
        m.save(update_fields=["status", "cancelled_at", "updated_at"])
    migration.refresh_from_db()
