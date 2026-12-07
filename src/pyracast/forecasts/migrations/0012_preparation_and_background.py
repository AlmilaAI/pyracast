from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation


def move_heartbeat(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    statuses = apps.get_model("forecasts", "DispatcherStatus")._default_manager.using(
        schema_editor.connection.alias
    )
    statuses.filter(pk="retrospective").update(phase="background")


def restore_heartbeat(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    statuses = apps.get_model("forecasts", "DispatcherStatus")._default_manager.using(
        schema_editor.connection.alias
    )
    statuses.filter(pk="reconcile").delete()
    statuses.filter(pk="background").update(phase="retrospective")


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("forecasts", "0011_outage_dispatch_phase"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="dispatcherstatus",
            name="dispatcherstatus_phase_chk",
        ),
        migrations.RunPython(move_heartbeat, restore_heartbeat),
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
                            "reconcile",
                            "background",
                            "outage_detection",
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
