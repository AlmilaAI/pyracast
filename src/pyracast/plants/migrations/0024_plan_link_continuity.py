from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

ACTIONS = [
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
    ("outage_history_rechecked", "Outage history rechecked"),
    ("plan_link_started", "Plan link started"),
    ("plan_link_reverified", "Plan link checked again"),
    ("plan_link_ended", "Plan link ended"),
    ("plan_link_revoked", "Plan link removed"),
    ("plan_basis_confirmed", "What the plan measures was confirmed"),
]


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("plants", "0023_background_service")]
    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="plantevent", name="plantevent_action_chk"),
        migrations.AlterField(
            model_name="plantevent",
            name="action",
            field=models.CharField(choices=ACTIONS, max_length=50),
        ),
        migrations.AddConstraint(
            model_name="plantevent",
            constraint=models.CheckConstraint(
                condition=models.Q(action__in=[action for action, _ in ACTIONS]),
                name="plantevent_action_chk",
            ),
        ),
    ]
