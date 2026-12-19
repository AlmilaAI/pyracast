from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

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


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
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
    ]
