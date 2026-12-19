from typing import ClassVar

import django.contrib.postgres.fields
from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary, RangeOperators
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.plants.models import TsTzRange

WHOLE_PLANT = ("plant_stopped", "unknown")


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("incidents", "0008_outage_candidate_retirement"),
        ("change_requests", "0004_schema_naming_convention"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident",
            name="effect",
            field=models.CharField(max_length=20, null=True),
        ),
        migrations.AddField(
            model_name="plantincident",
            name="stations_out",
            field=django.contrib.postgres.fields.ArrayField(
                base_field=models.PositiveSmallIntegerField(), default=list, size=None
            ),
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_declared_dc_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_dc_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_inverter_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_available_export_mw_chk"
        ),
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_plant_interval_excl"
        ),
        migrations.RemoveField(model_name="plantincident", name="declared_dc_mw"),
        migrations.RemoveField(model_name="plantincident", name="available_inverter_mw"),
        migrations.RemoveField(model_name="plantincident", name="available_export_mw"),
        migrations.AlterField(
            model_name="plantincident",
            name="effect",
            field=models.CharField(
                choices=[
                    ("plant_stopped", "Plant stopped"),
                    ("stations_out", "Inverter stations out"),
                    ("reduced_capacity", "Less panel capacity in service"),
                    ("unknown", "Effect unknown"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=ExclusionConstraint(
                condition=models.Q(cancelled_at__isnull=True, effect__in=WHOLE_PLANT),
                expressions=(
                    ("plant", RangeOperators.EQUAL),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), RangeOperators.OVERLAPS),
                ),
                name="plantincident_plant_interval_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    effect__in=["plant_stopped", "stations_out", "reduced_capacity", "unknown"]
                ),
                name="plantincident_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(effect="stations_out")
                    & ~models.Q(stations_out=[])
                    & models.Q(available_dc_mw__isnull=True)
                )
                | models.Q(
                    models.Q(stations_out=[]),
                    effect="reduced_capacity",
                    available_dc_mw__isnull=False,
                    available_dc_mw__gt=0,
                    available_dc_mw__lt=float("inf"),
                )
                | models.Q(
                    models.Q(stations_out=[]),
                    models.Q(available_dc_mw__isnull=True),
                    effect__in=WHOLE_PLANT,
                ),
                name="plantincident_effect_shape_chk",
            ),
        ),
    ]
