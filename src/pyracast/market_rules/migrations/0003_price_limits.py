from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

from pyracast.market_rules.migrations._append import append


def append_limits(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    append(apps, schema_editor, "price_limits.json")


def reverse_limits(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    append(apps, schema_editor, "price_limits.json", undo=True)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("market_rules", "0002_rates")]
    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RunPython(append_limits, reverse_limits)
    ]
