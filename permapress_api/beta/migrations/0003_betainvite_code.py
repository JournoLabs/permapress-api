from __future__ import annotations

from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("beta", "0002_betainvite_emailed_at"),
    ]

    operations = [
        migrations.AddField(
            model_name="betainvite",
            name="code",
            field=models.CharField(blank=True, default="", max_length=32),
        ),
    ]
