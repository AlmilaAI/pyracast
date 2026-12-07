from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("forecasts", "0007_remove_weather_reference"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="dispatcherstatus",
            name="dispatcherstatus_phase_chk",
        ),
        migrations.AlterField(
            model_name="dispatcherstatus",
            name="phase",
            field=models.CharField(
                choices=[
                    ("collection", "Collection"),
                    ("method", "Shadow forecasts"),
                    ("notifications", "Notifications"),
                    ("calibration", "Calibration"),
                    ("retention", "Retention"),
                    ("metering", "Metering"),
                ],
                max_length=20,
                primary_key=True,
                serialize=False,
            ),
        ),
        migrations.AddConstraint(
            model_name="dispatcherstatus",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "phase__in",
                        [
                            "collection",
                            "method",
                            "notifications",
                            "calibration",
                            "retention",
                            "metering",
                        ],
                    )
                ),
                name="dispatcherstatus_phase_chk",
            ),
        ),
    ]
