from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import stored_rows

REFUSALS = [
    ("too_few_members", "Too few members"),
    ("short_meter_history", "Short meter history"),
    ("short_analog_history", "Short analog history"),
    ("missing_hours", "Missing hours"),
    ("no_configuration", "No configuration"),
    ("unsupported_mounting", "Unsupported mounting"),
    ("undeclared_array_direction", "Array direction not declared"),
    ("unsupported_export_limit", "Unsupported export limit"),
    ("missing_inverter_capacity", "Inverter capacity not known"),
    ("unsupported_site_equipment", "Unsupported site equipment"),
    ("facts_incomplete", "Incomplete plant facts"),
    ("method_error", "Method error"),
    ("attempts_exhausted", "Attempts exhausted"),
]
REASON_VALUES = ["", *(value for value, _ in REFUSALS)]
NEW_REFUSAL_REASONS = ("undeclared_array_direction", "missing_inverter_capacity")


def refuse_new_refusal_reasons(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    if (
        stored_rows(apps, schema_editor, "method_forecasts.RetrospectiveUnit")
        .filter(reason__in=NEW_REFUSAL_REASONS)
        .exists()
    ):
        raise RuntimeError(
            "Cannot reverse method_forecasts/0009 while undeclared_array_direction or "
            "missing_inverter_capacity rows exist in RetrospectiveUnit."
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("method_forecasts", "0008_unsupported_layout_reasons"),
        ("plants", "0028_open_blend_v3_and_layout_refusals"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="retrospectiveunit",
            name="retrospectiveunit_reason_chk",
        ),
        migrations.AlterField(
            model_name="retrospectiveunit",
            name="reason",
            field=models.CharField(blank=True, choices=REFUSALS, default="", max_length=30),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(reason__in=REASON_VALUES),
                name="retrospectiveunit_reason_chk",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_new_refusal_reasons),
    ]
