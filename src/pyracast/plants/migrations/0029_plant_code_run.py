from typing import ClassVar

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.plants.models
from pyracast import schema_objects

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
    ("plant_code_proposed", "EIC code proposed"),
    ("plant_code_proposal_withdrawn", "EIC code proposal withdrawn"),
    ("plant_code_changed", "EIC code changed"),
    ("plant_code_removed", "EIC code removed"),
]


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0028_open_blend_v3_and_layout_refusals"),
        ("metering", "0018_plant_code_proposal"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantconfiguration",
            name="code_run",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="productionobservation",
            name="code_run",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="calibrationrun",
            name="code_run",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(code_run=0) | ~models.Q(eic=""),
                name="plantconfiguration_code_run_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_plant_starts_at_ends_at_uniq",
        ),
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_plant_interval_excl",
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.UniqueConstraint(
                condition=models.Q(is_current=True),
                fields=("plant", "code_run", "starts_at", "ends_at"),
                name="productionobservation_plant_run_interval_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=ExclusionConstraint(
                condition=models.Q(is_current=True, is_reverted=False),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    ("code_run", RangeOperators.EQUAL),
                    (
                        pyracast.plants.models.TsTzRange("starts_at", "ends_at", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ),
                name="productionobservation_plant_interval_excl",
            ),
        ),
        *schema_objects.operations("plants", "0029_plant_code_run"),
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
        migrations.AlterField(
            model_name="plantsubmission",
            name="eic",
            field=models.CharField(blank=True, default="", max_length=16, verbose_name="EIC code"),
        ),
        migrations.RemoveField(model_name="plantsubmission", name="eic"),
    ]
