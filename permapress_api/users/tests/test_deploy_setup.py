import pytest
from django.core.management import call_command
from django_celery_beat.models import PeriodicTask

from permapress_api.auto_publish.services import POLL_TASK_NAME


@pytest.mark.django_db
def test_deploy_setup_schedules_feed_polling_and_reruns_cleanly() -> None:
    call_command("deploy_setup")
    call_command("deploy_setup")
    task = PeriodicTask.objects.get(name=POLL_TASK_NAME)
    assert task.enabled
    assert task.task == "permapress_api.auto_publish.tasks.poll_all_feed_pipelines"
