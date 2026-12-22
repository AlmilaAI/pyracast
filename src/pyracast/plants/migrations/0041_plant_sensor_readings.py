from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0040_plant_next_stop_check_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PlantSensorReading",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="plants.plant",
                    ),
                ),
                (
                    "production_import",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="sensor_readings",
                        to="plants.productionimport",
                    ),
                ),
                (
                    "quantity",
                    models.CharField(
                        choices=[("light", "Light"), ("panel_temperature", "Panel Temperature")],
                        max_length=20,
                    ),
                ),
                (
                    "plane",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("panel", "Panel"),
                            ("horizontal", "Horizontal"),
                            ("unknown", "Unknown"),
                        ],
                        default="",
                        max_length=10,
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("interval_minutes", models.PositiveSmallIntegerField()),
                ("value", models.FloatField(db_comment="Light in W/m²; panel temperature in °C.")),
                (
                    "mark",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("impossible", "Impossible"),
                            ("frozen", "Frozen"),
                            ("night_offset", "Night Offset"),
                            ("jump", "Jump"),
                        ],
                        default="",
                        max_length=12,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "quantity", "starts_at"),
                        name="plantsensorreading_plant_quantity_start_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("interval_minutes__in", (15, 30, 60))),
                        name="plantsensorreading_interval_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("quantity__in", ["light", "panel_temperature"])),
                        name="plantsensorreading_quantity_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("plane__in", ["", "panel", "horizontal", "unknown"])),
                        name="plantsensorreading_plane_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("mark__in", ["", "impossible", "frozen", "night_offset", "jump"])
                        ),
                        name="plantsensorreading_mark_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("quantity", "light"), models.Q(("plane", ""), _negated=True)),
                            models.Q(("quantity", "panel_temperature"), ("plane", "")),
                            _connector="OR",
                        ),
                        name="plantsensorreading_light_plane_chk",
                    ),
                ]
            },
        ),
        migrations.RemoveConstraint(
            model_name="productionimportjob",
            name="productionimportjob_plant_sha_uniq",
        ),
        migrations.AddField(
            model_name="productionimportjob",
            name="sensors_only",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="productionimport_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("sensors_only", False), ("status", "succeeded")),
                fields=("plant", "file_sha256"),
                name="productionimportjob_plant_sha_uniq",
            ),
        ),
        *operations("plants", "0041_plant_sensor_readings"),
    ]
