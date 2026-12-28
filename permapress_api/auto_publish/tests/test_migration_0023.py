"""The code before 0023 can still create runs after it: deploys migrate first."""

import pytest
from django.db import connection
from django.db.migrations.loader import MigrationLoader

from permapress_api.auto_publish.models import FeedItemRun
from permapress_api.auto_publish.models import FeedPipeline

pytestmark = pytest.mark.django_db


def test_a_run_inserted_without_the_stand_in_columns_gets_empty_lists():
    before = ("auto_publish", "0022_flag_runs_sent_without_a_key")
    old_apps = MigrationLoader(connection).project_state(before).apps
    old_run_model = old_apps.get_model("auto_publish", "FeedItemRun")
    pipeline = FeedPipeline.objects.create(
        wallet_address="0x00000000000000000000000000000000000000d3",
        publication_seed_uid="pub",
        feed_url="https://example.com/rss",
    )

    old_run = old_run_model.objects.create(pipeline_id=pipeline.pk, item_key="a")

    run = FeedItemRun.objects.get(pk=old_run.pk)
    assert run.stand_ins_to_mint == []
    assert run.new_stand_ins == []
