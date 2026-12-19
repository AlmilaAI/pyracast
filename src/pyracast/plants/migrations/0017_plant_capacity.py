from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0016_configuration_location"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PlantCapacity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("workspace", "Workspace"),
                            ("platform", "Platform"),
                            ("system", "System"),
                        ],
                        max_length=9,
                    ),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="capacity_revisions",
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "revision"), name="plantcapacity_revision_uniq"
                    ),
                    models.UniqueConstraint(
                        fields=("id", "plant"), name="plantcapacity_id_plant_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(revision__gt=0), name="plantcapacity_revision_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(origin__in=["workspace", "platform", "system"]),
                        name="plantcapacity_origin_chk",
                    ),
                ]
            },
        ),
        migrations.CreateModel(
            name="PlantCapacityRow",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("entry", models.PositiveIntegerField()),
                ("first_day", models.DateField()),
                ("export_limit_mw", models.FloatField()),
                ("dc_capacity_mw", models.FloatField()),
                (
                    "capacity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rows",
                        to="plants.plantcapacity",
                    ),
                ),
            ],
            options={
                "ordering": ("first_day",),
                "constraints": [
                    models.UniqueConstraint(
                        fields=("capacity", "entry"), name="plantcapacityrow_entry_uniq"
                    ),
                    models.UniqueConstraint(
                        fields=("capacity", "first_day"), name="plantcapacityrow_day_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(entry__gt=0), name="plantcapacityrow_entry_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(dc_capacity_mw__gt=0, dc_capacity_mw__lt=float("inf")),
                        name="plantcapacityrow_dc_capacity_mw_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(export_limit_mw__gt=0, export_limit_mw__lt=float("inf")),
                        name="plantcapacityrow_export_limit_mw_chk",
                    ),
                ],
            },
        ),
        migrations.AddField(
            model_name="methodissue",
            name="capacity",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="capacity",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.AddField(
            model_name="calibrationrun",
            name="capacity",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        *operations("plants", "0017_plant_capacity"),
    ]
