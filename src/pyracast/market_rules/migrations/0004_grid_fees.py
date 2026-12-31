from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

from pyracast.market_rules.migrations._append import append


def append_fees(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    append(apps, schema_editor, "grid_fees.json")


def reverse_fees(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    append(apps, schema_editor, "grid_fees.json", undo=True)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("market_rules", "0003_price_limits")]
    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RunPython(append_fees, reverse_fees)
    ]
