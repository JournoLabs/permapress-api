"""
Turn off pipelines still on for wallets whose subscription had already ended
(0222). Until now the poll skipped them and left them on. No email: these ended
before the owner could have been told this would happen.
"""

from django.conf import settings
from django.db import migrations
from django.utils import timezone

ENDED_STATUSES = ("canceled", "unpaid", "incomplete_expired")


def turn_off_ended(apps, schema_editor):
    FeedPipeline = apps.get_model("auto_publish", "FeedPipeline")
    Subscription = apps.get_model("billing", "Subscription")
    ended = Subscription.objects.filter(status__in=ENDED_STATUSES).values_list(
        "wallet_address",
        flat=True,
    )
    count = FeedPipeline.objects.filter(
        chain_id=int(settings.CHAIN_ID),
        wallet_address__in=list(ended),
        enabled=True,
    ).update(enabled=False, off_reason="premium_ended", turned_off_at=timezone.now())
    print(f"\n  0222: turned off {count} pipeline(s) whose Premium had ended")  # noqa: T201


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0003_premium_ended_fields"),
        ("billing", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(turn_off_ended, migrations.RunPython.noop),
    ]
