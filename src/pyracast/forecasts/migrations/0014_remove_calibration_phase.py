from typing import ClassVar

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps

from pyracast.db import stored_rows


def forget_calibration_phase(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, editor, "forecasts.DispatcherStatus").filter(phase="calibration").delete()


class Migration(migrations.Migration):
    dependencies: ClassVar = [("forecasts", "0013_restore_hold")]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(forget_calibration_phase, migrations.RunPython.noop),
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
                    ("reconcile", "Plant preparation"),
                    ("background", "Background work"),
                    ("outage_detection", "Outage detection"),
                    ("notifications", "Notifications"),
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
                            "reconcile",
                            "background",
                            "outage_detection",
                            "notifications",
                            "retention",
                            "metering",
                        ],
                    )
                ),
                name="dispatcherstatus_phase_chk",
            ),
        ),
    ]
