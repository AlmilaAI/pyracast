from typing import ClassVar

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps

from pyracast.db import stored_rows

GAPS = [("missing", "Missing"), ("unreadable", "Unreadable")]


def forget_late_gaps(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """They hold no values. A run without a row is read again."""
    stored_rows(apps, schema_editor, "weather_centres.CentreRun").filter(gap="late").delete()


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0003_icon_run"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(forget_late_gaps, migrations.RunPython.noop),
        migrations.RemoveConstraint(model_name="centrerun", name="centrerun_gap_chk"),
        migrations.AlterField(
            model_name="centrerun",
            name="gap",
            field=models.CharField(blank=True, choices=GAPS, default="", max_length=10),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.CheckConstraint(
                condition=models.Q(gap__in=["", *(gap for gap, _ in GAPS)]),
                name="centrerun_gap_chk",
            ),
        ),
    ]
