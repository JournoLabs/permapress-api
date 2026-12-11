from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0012_run_publishing_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="feeditemrun",
            name="publish_try",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="nonce_from_block",
            field=models.PositiveBigIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="nonce_sender",
            field=models.CharField(blank=True, default="", max_length=42),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="needs_check",
            field=models.BooleanField(default=False),
        ),
    ]
