from typing import ClassVar

from django.apps.registry import Apps
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.plants.models
from pyracast import schema_objects
from pyracast.db import fire_deferred_checks, stored_rows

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
PLANT_CODE_ACTIONS = [
    "plant_code_proposed",
    "plant_code_proposal_withdrawn",
    "plant_code_changed",
    "plant_code_removed",
]


def backfill_code_runs(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM plants_plantconfiguration AS k
            JOIN metering_epiasconnection AS c ON c.plant_id = k.plant_id
            WHERE k.eic <> ''
              AND (
                  SELECT COUNT(DISTINCT rr.code_run_start)
                  FROM metering_epiasconnectionrevision AS rr
                  WHERE rr.connection_id = c.id
                    AND rr.eic = k.eic
              ) > 1
            """
        )
        ambiguous = int(cursor.fetchone()[0])
        if ambiguous > 0:
            raise ValueError(
                f"Plant code run migration refused: refused_config_multiple_code_runs={ambiguous}"
            )
        cursor.execute(
            """
            WITH config_runs AS (
                SELECT
                    k.id AS configuration_id,
                    CASE
                        WHEN k.eic = '' THEN 0
                        ELSE COALESCE(
                            (
                                SELECT MIN(rr.code_run_start)
                                FROM metering_epiasconnection AS c
                                JOIN metering_epiasconnectionrevision AS rr
                                    ON rr.connection_id = c.id
                                WHERE c.plant_id = k.plant_id
                                  AND rr.eic = k.eic
                            ),
                            0
                        )
                    END AS code_run
                FROM plants_plantconfiguration AS k
            )
            UPDATE plants_plantconfiguration AS k
            SET code_run = cr.code_run
            FROM config_runs AS cr
            WHERE k.id = cr.configuration_id
            """
        )
        cursor.execute(
            "ALTER TABLE plants_productionobservation "
            "DISABLE TRIGGER productionobservation_revision_guard"
        )
        try:
            cursor.execute(
                """
                UPDATE plants_productionobservation AS o
                SET code_run = k.code_run
                FROM plants_plantconfiguration AS k
                WHERE o.configuration_id = k.id
                """
            )
            fire_deferred_checks(schema_editor)
        finally:
            cursor.execute(
                "ALTER TABLE plants_productionobservation "
                "ENABLE TRIGGER productionobservation_revision_guard"
            )


def guard_reverse_observations(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Test-only reverse: refuses when current observations across code runs would violate the
    0028 per-plant unique or non-overlap constraints."""
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1
                FROM plants_productionobservation AS a
                JOIN plants_productionobservation AS b
                    ON b.plant_id = a.plant_id
                   AND b.id > a.id
                   AND a.is_current = TRUE
                   AND b.is_current = TRUE
                WHERE (a.starts_at = b.starts_at AND a.ends_at = b.ends_at)
                   OR (
                       a.is_reverted = FALSE
                       AND b.is_reverted = FALSE
                       AND a.starts_at < b.ends_at
                       AND a.ends_at > b.starts_at
                   )
            ) AS conflicts
            """
        )
        conflicts = int(cursor.fetchone()[0])
        if conflicts > 0:
            raise ValueError(
                f"Cannot reverse plants 0029: overlapping_current_observations={conflicts}"
            )


def forget_plant_code_events(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "plants.PlantEvent").filter(
        action__in=PLANT_CODE_ACTIONS
    ).delete()


class Migration(migrations.Migration):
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
        migrations.RunPython(backfill_code_runs, migrations.RunPython.noop),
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
        migrations.RunPython(migrations.RunPython.noop, guard_reverse_observations),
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
        migrations.RunPython(migrations.RunPython.noop, forget_plant_code_events),
        migrations.AlterField(
            model_name="plantsubmission",
            name="eic",
            field=models.CharField(blank=True, default="", max_length=16, verbose_name="EIC code"),
        ),
        migrations.RemoveField(model_name="plantsubmission", name="eic"),
    ]
