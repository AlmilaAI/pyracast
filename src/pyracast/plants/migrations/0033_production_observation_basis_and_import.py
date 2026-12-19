from datetime import timedelta
from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.plants.models
from pyracast import schema_objects

MEASUREMENT_BASIS_CHOICES = [
    ("net_export", "Energy delivered to the grid"),
    ("ac_generation", "Inverter output"),
]
IMPORT_UNIT_CHOICES = [
    ("MWh", "MWh"),
    ("kWh", "kWh"),
    ("kW", "kW"),
]


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0032_method_facts_origin"),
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
        *schema_objects.operations("plants", "0033_production_observation_basis_and_import"),
    ]
