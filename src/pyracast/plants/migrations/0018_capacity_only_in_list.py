from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0017_plant_capacity"),
        ("incidents", "0007_declared_panel_capacity"),
        ("method_forecasts", "0006_retrospective_capacity"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="plantevent",
            name="plantevent_action_chk",
        ),
        migrations.AlterField(
            model_name="plantevent",
            name="action",
            field=models.CharField(
                choices=[
                    ("capacity_changed", "Capacity changed"),
                    ("submission_saved", "Submission saved"),
                    ("configuration_created", "Technical details revision created"),
                    ("plant_renamed", "Plant renamed"),
                    ("observations_imported", "Observations imported"),
                    ("production_changed", "Production changed"),
                    ("epias_connected", "EPIAS connected"),
                    ("epias_disconnected", "EPIAS disconnected"),
                    ("calibration_requested", "Calibration requested"),
                    ("calibration_scheduled", "Calibration scheduled"),
                    ("calibration_completed", "Calibration completed"),
                    ("calibration_activated", "Calibration activated"),
                    ("calibration_automatically_activated", "Calibration automatically activated"),
                    ("calibration_reset", "Calibration reset"),
                    ("calibration_automation_enabled", "Automatic calibration enabled"),
                    ("calibration_automation_disabled", "Automatic calibration disabled"),
                    ("calibration_automatic_skipped", "Automatic calibration skipped"),
                ],
                max_length=50,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "action__in",
                        [
                            "capacity_changed",
                            "submission_saved",
                            "configuration_created",
                            "plant_renamed",
                            "observations_imported",
                            "production_changed",
                            "epias_connected",
                            "epias_disconnected",
                            "calibration_requested",
                            "calibration_scheduled",
                            "calibration_completed",
                            "calibration_activated",
                            "calibration_automatically_activated",
                            "calibration_reset",
                            "calibration_automation_enabled",
                            "calibration_automation_disabled",
                            "calibration_automatic_skipped",
                        ],
                    )
                ),
                name="plantevent_action_chk",
            ),
        ),
        migrations.RemoveField(model_name="plantmethodfacts", name="facts"),
        *(
            migrations.RemoveConstraint(model_name=model, name=f"{model}_{field}_chk")
            for model in ("plantsubmission", "plantconfiguration")
            for field in ("dc_capacity_mw", "export_limit_mw")
        ),
        *(
            migrations.RemoveField(model_name=model, name=field)
            for model in ("plantsubmission", "plantconfiguration")
            for field in ("dc_capacity_mw", "export_limit_mw")
        ),
    ]
