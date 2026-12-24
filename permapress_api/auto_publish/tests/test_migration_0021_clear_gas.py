"""0021 clears gas read from the whole transaction, column and saved reports."""

from importlib import import_module

import pytest
from django.apps import apps

from permapress_api.auto_publish.models import MigrationCandidate

pytestmark = pytest.mark.django_db

GAS = 900_000


def clear():
    name = "permapress_api.auto_publish.migrations.0021_clear_old_gas_used"
    import_module(name).clear_gas(apps, None)


def test_clears_gas_and_keeps_the_rest(ready_migration):
    m = ready_migration
    m.candidates.update(gas_used=GAS, bytes_uploaded=2000)
    m.report = {
        "discovery": {"overall": {"recall": 0.5}},
        "cost": {
            "posts": [{"url": "https://ghost.test/a", "bytes": 2000, "gas": GAS}],
            "totals": {"posts": 1, "bytes": 2000, "gas": GAS},
            "perPost": {"bytes": 2000, "gas": GAS},
            "gasMissing": 0,
            "bytesUploadedIsLowerBound": True,
        },
    }
    m.save(update_fields=["report"])

    clear()

    assert not MigrationCandidate.objects.filter(gas_used__isnull=False).exists()
    assert not m.candidates.exclude(bytes_uploaded=2000).exists()
    m.refresh_from_db()
    assert m.report == {
        "discovery": {"overall": {"recall": 0.5}},
        "cost": {
            "posts": [{"url": "https://ghost.test/a", "bytes": 2000, "gas": None}],
            "totals": {"posts": 1, "bytes": 2000, "gas": None},
            "perPost": {"bytes": 2000, "gas": None},
            "gasMissing": 1,
            "bytesUploadedIsLowerBound": True,
        },
    }


def test_leaves_a_missing_report_alone(ready_migration):
    clear()
    ready_migration.refresh_from_db()
    assert ready_migration.report is None
