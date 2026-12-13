from datetime import timedelta
from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.plants.models
from pyracast import schema_objects
from pyracast.db import fire_deferred_checks

MEASUREMENT_BASIS_CHOICES = [
    ("net_export", "Energy delivered to the grid"),
    ("ac_generation", "Inverter output"),
]
IMPORT_UNIT_CHOICES = [
    ("MWh", "MWh"),
    ("kWh", "kWh"),
    ("kW", "kW"),
]


def backfill_observation_basis(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "ALTER TABLE plants_productionobservation "
            "DISABLE TRIGGER productionobservation_revision_guard"
        )
        try:
            cursor.execute(
                """
                UPDATE plants_productionobservation AS o
                SET measurement_basis = k.measurement_basis
                FROM plants_plantconfiguration AS k
                WHERE o.configuration_id = k.id
                """
            )
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM plants_productionobservation
                WHERE measurement_basis IS NULL
                """
            )
            missing = int(cursor.fetchone()[0])
            if missing > 0:
                raise RuntimeError(
                    "Production observation basis migration refused: "
                    f"null measurement_basis={missing}"
                )
            cursor.execute(
                """
                SELECT COUNT(*)
                FROM plants_productionobservation AS o
                JOIN plants_productionobservation AS previous
                  ON previous.id = o.supersedes_id
                WHERE o.measurement_basis <> previous.measurement_basis
                """
            )
            cross_basis = int(cursor.fetchone()[0])
            if cross_basis > 0:
                raise RuntimeError(
                    "Production observation basis migration refused: "
                    f"cross_basis_supersedes={cross_basis} cross measurement_basis"
                )
            fire_deferred_checks(schema_editor)
        finally:
            cursor.execute(
                "ALTER TABLE plants_productionobservation "
                "ENABLE TRIGGER productionobservation_revision_guard"
            )


def guard_reverse_fifteen_minute_observations(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*)
            FROM plants_productionobservation
            WHERE ends_at = starts_at + interval '15 minutes'
            """
        )
        quarters = int(cursor.fetchone()[0])
        if quarters > 0:
            raise ValueError(
                f"Cannot reverse plants 0032: 15-minute observations exist ({quarters})"
            )


def guard_reverse_dual_basis_observations(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT COUNT(*) FROM (
                SELECT 1
                FROM plants_productionobservation AS a
                JOIN plants_productionobservation AS b
                  ON b.plant_id = a.plant_id
                 AND b.code_run = a.code_run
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
                f"Cannot reverse plants 0032: overlapping_current_observations={conflicts}"
            )


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0031_open_blend_v4"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ProductionImport",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("import_key", models.UUIDField()),
                ("file_sha256", models.CharField(max_length=64)),
                ("file_name", models.CharField(max_length=255)),
                ("unit", models.CharField(choices=IMPORT_UNIT_CHOICES, max_length=8)),
                ("interval_minutes", models.PositiveSmallIntegerField(blank=True, null=True)),
                (
                    "measurement_basis",
                    models.CharField(choices=MEASUREMENT_BASIS_CHOICES, max_length=20),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "imported_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="production_imports",
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("id", "plant", "measurement_basis"),
                        name="productionimport_id_plant_basis_uniq",
                    ),
                    models.UniqueConstraint(
                        fields=("plant", "import_key"),
                        name="productionimport_plant_key_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("unit__in", ["MWh", "kWh", "kW"])),
                        name="productionimport_unit_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("measurement_basis__in", ["net_export", "ac_generation"])
                        ),
                        name="productionimport_measurement_basis_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("interval_minutes__isnull", True),
                            ("interval_minutes__in", (15, 30, 60)),
                            _connector="OR",
                        ),
                        name="productionimport_interval_minutes_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("file_sha256__regex", "^[0-9a-f]{64}$")),
                        name="productionimport_file_sha256_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("file_name__regex", "^\\s*$"), _negated=True),
                        name="productionimport_file_name_chk",
                    ),
                ],
            },
        ),
        migrations.AlterField(
            model_name="calibrationrun",
            name="measurement_selection_policy",
            field=models.CharField(
                default="manual-over-settlement-over-provisional-hour-v3", max_length=80
            ),
        ),
        migrations.AddField(
            model_name="productionobservation",
            name="measurement_basis",
            field=models.CharField(choices=MEASUREMENT_BASIS_CHOICES, max_length=20, null=True),
        ),
        migrations.AddField(
            model_name="productionobservation",
            name="production_import",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="observations",
                to="plants.productionimport",
            ),
        ),
        migrations.RunPython(backfill_observation_basis, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="productionobservation",
            name="measurement_basis",
            field=models.CharField(choices=MEASUREMENT_BASIS_CHOICES, max_length=20),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="productionobservation_measurement_basis_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_ends_at_chk",
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse_fifteen_minute_observations),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(("ends_at", models.F("starts_at") + timedelta(minutes=15)))
                | models.Q(("ends_at", models.F("starts_at") + timedelta(minutes=30)))
                | models.Q(("ends_at", models.F("starts_at") + timedelta(minutes=60))),
                name="productionobservation_ends_at_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_plant_run_interval_uniq",
        ),
        migrations.RemoveConstraint(
            model_name="productionobservation",
            name="productionobservation_plant_interval_excl",
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse_dual_basis_observations),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("is_current", True)),
                fields=("plant", "code_run", "measurement_basis", "starts_at", "ends_at"),
                name="productionobservation_plant_run_basis_interval_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=ExclusionConstraint(
                condition=models.Q(("is_current", True), ("is_reverted", False)),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    ("code_run", RangeOperators.EQUAL),
                    ("measurement_basis", RangeOperators.EQUAL),
                    (
                        pyracast.plants.models.TsTzRange("starts_at", "ends_at", RangeBoundary()),
                        RangeOperators.OVERLAPS,
                    ),
                ),
                name="productionobservation_plant_interval_excl",
            ),
        ),
        *schema_objects.operations("plants", "0032_production_observation_basis_and_import"),
    ]
