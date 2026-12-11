from __future__ import annotations

from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("beta", "0001_initial"),
    ]

    operations = [
        migrations.AddField(
            model_name="betainvite",
            name="emailed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
