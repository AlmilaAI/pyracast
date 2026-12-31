from typing import Any, ClassVar

from django.db import migrations, models

REASONS = (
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
    ("delivery_protected", "Used by a forecast email"),
    ("superseded_inputs", "Plant records changed"),
    ("invalid_evidence", "Stored outage records invalid"),
    ("deleted", "Model forecast deleted"),
    ("live_deleted", "Live forecast deleted"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        ("method_forecasts", "0003_keptpast_finished_at"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(
            model_name="retrospectiveunit",
            name="retrospectiveunit_reason_chk",
        ),
        migrations.AlterField(
            model_name="retrospectiveunit",
            name="reason",
            field=models.CharField(blank=True, choices=REASONS, default="", max_length=30),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(reason__in=["", *(value for value, _ in REASONS)]),
                name="retrospectiveunit_reason_chk",
            ),
        ),
    ]
