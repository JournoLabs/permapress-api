from django.apps import AppConfig


class AutoPublishConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "permapress_api.auto_publish"
    verbose_name = "Auto-publish"
