"""
Clear every Re-publish post's gas, in the column and in saved reports. feed-publish
looked for the post's UserOp on the wrong EntryPoint and fell back to the whole
transaction's gas, and nothing marks which values came from that. migration_report
reads the gas again for a sealed post that has none.
"""

from django.db import migrations


def clear_gas(apps, schema_editor):
    MigrationCandidate = apps.get_model("auto_publish", "MigrationCandidate")
    Migration = apps.get_model("auto_publish", "Migration")
    count = MigrationCandidate.objects.filter(gas_used__isnull=False).update(
        gas_used=None,
    )
    reports = 0
    for m in Migration.objects.filter(report__isnull=False).only("pk", "report"):
        cost = (m.report or {}).get("cost")
        if not cost:
            continue
        for part in (*cost["posts"], cost["totals"], cost["perPost"]):
            part["gas"] = None
        cost["gasMissing"] = len(cost["posts"])
        Migration.objects.filter(pk=m.pk).update(report=m.report)
        reports += 1
    print(f"\n  cleared gas on {count} post(s) and in {reports} report(s)")  # noqa: T201


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0020_republish_approval"),
    ]

    operations = [
        migrations.RunPython(clear_gas, migrations.RunPython.noop),
    ]
