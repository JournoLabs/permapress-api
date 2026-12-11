"""
A support access row, all off, for every wallet that already has a subscription
(0219): they bought Premium before it included support access, so it starts off
and the owner turns it on in Settings.
"""

from django.db import migrations


def create_off_rows(apps, schema_editor):
    Subscription = apps.get_model("billing", "Subscription")
    SupportAccess = apps.get_model("auto_publish", "SupportAccess")
    have = set(SupportAccess.objects.values_list("wallet_address", flat=True))
    SupportAccess.objects.bulk_create(
        SupportAccess(wallet_address=wallet)
        for wallet in Subscription.objects.values_list("wallet_address", flat=True)
        if wallet not in have
    )


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0005_support_access"),
        ("billing", "0001_initial"),
    ]

    operations = [
        migrations.RunPython(create_off_rows, migrations.RunPython.noop),
    ]
