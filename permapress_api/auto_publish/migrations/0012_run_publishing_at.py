from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("auto_publish", "0011_pipeline_create_key"),
    ]

    operations = [
        migrations.AddField(
            model_name="feeditemrun",
            name="publishing_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
    ]
