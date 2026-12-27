"""
Send runs that may have gone out before nonce keys to support. Such a run is still
`publishing` with no block saved, or `awaiting_signer` with no `queued_at` (it meant
publishing before 0010). Nothing on chain ties what it published to the run, so
trying it again could publish it twice. A few that sent nothing are caught too; staff
clear those in the run admin.
"""

from datetime import timedelta

from django.db import migrations
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.db.models.functions import Greatest
from django.utils import timezone

MAY_HAVE_GONE_OUT = (
    "This post may have been published before PermaPress stopped. Support needs to "
    "check it before it can be tried again."
)
# No worker can still be on a run this old.
QUIET_FOR = timedelta(hours=1)


def flag_runs(apps, schema_editor):
    FeedItemRun = apps.get_model("auto_publish", "FeedItemRun")
    count = (
        FeedItemRun.objects.filter(
            Q(status="publishing") | Q(status="awaiting_signer", queued_at=None),
            nonce_from_block=None,
        )
        .annotate(
            moved_at=Greatest(
                Coalesce("queued_at", "created_at"),
                Coalesce("publishing_at", "created_at"),
            ),
        )
        .filter(moved_at__lt=timezone.now() - QUIET_FOR)
        .update(status="failed", needs_check=True, error=MAY_HAVE_GONE_OUT)
    )
    print(f"\n  sent {count} run(s) to support")  # noqa: T201


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0021_clear_old_gas_used"),
    ]

    operations = [
        migrations.RunPython(flag_runs, migrations.RunPython.noop),
    ]
