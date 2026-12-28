import django.db.models.deletion
import django.utils.timezone
from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0022_flag_runs_sent_without_a_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="feeditemrun",
            name="stand_ins_to_mint",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.AddField(
            model_name="feeditemrun",
            name="new_stand_ins",
            field=models.JSONField(blank=True, db_default=[], default=list),
        ),
        migrations.CreateModel(
            name="StandInMint",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("kept_for", models.CharField(max_length=128)),
                ("name", models.TextField()),
                ("name_key", models.TextField()),
                (
                    "seed_uid",
                    models.CharField(blank=True, default="", max_length=128),
                ),
                ("publish_try", models.PositiveIntegerField(default=1)),
                (
                    "nonce_from_block",
                    models.PositiveBigIntegerField(blank=True, null=True),
                ),
                (
                    "nonce_sender",
                    models.CharField(blank=True, default="", max_length=42),
                ),
                ("needs_check", models.BooleanField(default=False)),
                (
                    "created_at",
                    models.DateTimeField(default=django.utils.timezone.now),
                ),
                (
                    "pipeline",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="stand_in_mints",
                        to="auto_publish.feedpipeline",
                    ),
                ),
                (
                    "run",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="stand_in_mints",
                        to="auto_publish.feeditemrun",
                    ),
                ),
            ],
            options={
                "verbose_name": "stand-in mint",
                "verbose_name_plural": "stand-in mints",
                "constraints": [
                    models.UniqueConstraint(
                        fields=("pipeline", "kept_for", "name_key"),
                        name="auto_publish_stand_in_mint_one_per_name",
                    ),
                ],
            },
        ),
    ]
