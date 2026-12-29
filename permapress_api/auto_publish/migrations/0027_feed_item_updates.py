import django.db.models.deletion
import django.utils.timezone
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0026_feedlink_unread_since"),
    ]

    operations = [
        # Every pipeline made before 0269 asks: its owner turned it on for new items only.
        # So does one the old code creates before a deploy swaps it out.
        migrations.AddField(
            model_name="feedpipeline",
            name="on_item_change",
            field=models.CharField(db_default="ask", default="publish", max_length=16),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="source_item",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="head",
            field=models.JSONField(blank=True, null=True),
        ),
        migrations.CreateModel(
            name="FeedItemUpdate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("settling", "Settling"), ("checking", "Checking the site"), ("held", "Held"), ("awaiting_signer", "Queued"), ("publishing", "Publishing"), ("sealed", "Sealed"), ("failed", "Failed"), ("left", "Left"), ("skipped", "Skipped")], default="settling", max_length=32)),
                ("hold_reason", models.CharField(blank=True, choices=[("ask", "Ask me"), ("shrank", "Body shrank by more than half"), ("many", "Many items changed in one poll"), ("owner_edited", "Changed in PermaPress"), ("head_unknown", "Can't tell whether it changed in PermaPress"), ("missing", "A required field is empty"), ("link", "The site doesn't link back")], default="", max_length=16)),
                ("raw_item", models.JSONField(default=dict)),
                ("changed_fields", models.JSONField(default=list)),
                ("property_bag", models.JSONField(blank=True, null=True)),
                ("patch", models.JSONField(blank=True, null=True)),
                ("many_at", models.DateTimeField(blank=True, null=True)),
                ("error", models.TextField(blank=True, default="")),
                ("first_seen_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("changed_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("settled_at", models.DateTimeField(blank=True, null=True)),
                ("queued_at", models.DateTimeField(blank=True, null=True)),
                ("publishing_at", models.DateTimeField(blank=True, null=True)),
                ("sealed_at", models.DateTimeField(blank=True, null=True)),
                ("override_head", models.BooleanField(default=False)),
                ("released", models.BooleanField(default=False)),
                ("publish_try", models.PositiveIntegerField(default=1)),
                ("nonce_from_block", models.PositiveBigIntegerField(blank=True, null=True)),
                ("nonce_sender", models.CharField(blank=True, default="", max_length=42)),
                ("needs_check", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(db_index=True, default=django.utils.timezone.now)),
                ("run", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="updates", to="auto_publish.feeditemrun")),
            ],
            options={
                "verbose_name": "feed item update",
                "verbose_name_plural": "feed item updates",
                "ordering": ["-created_at"],
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("status__in", ["settling", "checking", "held", "awaiting_signer", "publishing"])),
                        fields=("run",),
                        name="auto_publish_feeditemupdate_one_open_per_run",
                    ),
                ],
            },
        ),
    ]
