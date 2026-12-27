"""A new column on an existing table needs `null=True` or a `db_default`.

Deploys migrate before they replace the app containers, so the old code inserts rows
without the column until the swap. Django drops a plain `default` from the column.
"""

from django.apps import apps
from django.db.migrations.loader import MigrationLoader
from django.db.migrations.operations import AddField
from django.db.migrations.operations import CreateModel

# The last migration of each app from before this rule. Never raise a number.
BEFORE_THE_RULE = {"auto_publish": 22, "billing": 3, "beta": 3, "handles": 2}


def columns_old_code_cannot_insert(migration) -> list[str]:
    created = {
        op.name_lower for op in migration.operations if isinstance(op, CreateModel)
    }
    return [
        f"{migration.app_label}.{migration.name}: {op.model_name}.{op.name}"
        for op in migration.operations
        if isinstance(op, AddField)
        and op.model_name_lower not in created
        and not (
            op.field.many_to_many
            or op.field.null
            or op.field.has_db_default()
            or op.field.generated
        )
    ]


def test_new_columns_let_the_old_code_insert():
    local = {
        config.label
        for config in apps.get_app_configs()
        if config.name.startswith("permapress_api.")
    }
    broken = [
        column
        for (app, name), migration in MigrationLoader(None).disk_migrations.items()
        if app in local and int(name[:4]) > BEFORE_THE_RULE.get(app, 0)
        for column in columns_old_code_cannot_insert(migration)
    ]
    assert broken == [], "Add null=True or a db_default to these columns."
