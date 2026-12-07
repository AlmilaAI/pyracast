from typing import ClassVar

import django.contrib.postgres.fields
import django.db.models.functions.comparison
import django.db.models.functions.math
import django.db.models.lookups
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar[list[tuple[str, str]]] = []

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="HostedRun",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        db_comment="Stored hosted weather row identifier.",
                        primary_key=True,
                        serialize=False,
                    ),
                ),
                (
                    "model",
                    models.CharField(
                        choices=[
                            ("icon_global", "icon_global"),
                            ("ecmwf_ifs025", "ecmwf_ifs025"),
                            ("ecmwf_aifs025_single", "ecmwf_aifs025_single"),
                            ("gfs_global", "gfs_global"),
                        ],
                        db_comment="Open-Meteo model identifier.",
                        max_length=30,
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("single_run", "single_run"),
                            ("fixed_24h", "fixed_24h"),
                            ("fixed_48h", "fixed_48h"),
                        ],
                        db_comment="Named run or fixed lead in hours.",
                        max_length=10,
                    ),
                ),
                (
                    "run_time",
                    models.DateTimeField(
                        db_comment="Named run initialization in UTC, null for fixed leads.",
                        null=True,
                    ),
                ),
                (
                    "first_hour",
                    models.DateTimeField(db_comment="Start of the first stored hour in UTC."),
                ),
                (
                    "hour_count",
                    models.PositiveSmallIntegerField(
                        db_comment="Number of consecutive hourly values per array."
                    ),
                ),
                (
                    "latitude",
                    models.DecimalField(
                        db_comment="Requested latitude in decimal degrees.",
                        decimal_places=2,
                        max_digits=5,
                    ),
                ),
                (
                    "longitude",
                    models.DecimalField(
                        db_comment="Requested longitude in decimal degrees.",
                        decimal_places=2,
                        max_digits=5,
                    ),
                ),
                (
                    "mode",
                    models.CharField(
                        choices=[("paid", "paid"), ("free", "free")],
                        db_comment="Paid or free Open-Meteo access.",
                        max_length=4,
                    ),
                ),
                (
                    "cell_latitude",
                    models.FloatField(db_comment="Provider grid-cell latitude in decimal degrees."),
                ),
                (
                    "cell_longitude",
                    models.FloatField(
                        db_comment="Provider grid-cell longitude in decimal degrees."
                    ),
                ),
                ("elevation_m", models.FloatField(db_comment="Provider elevation in metres.")),
                (
                    "ghi",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True),
                        db_comment="Hourly mean global horizontal irradiance in W/m².",
                    ),
                ),
                (
                    "dni",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True),
                        db_comment="Hourly mean direct normal irradiance in W/m².",
                    ),
                ),
                (
                    "dhi",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True),
                        db_comment="Hourly mean diffuse horizontal irradiance in W/m².",
                    ),
                ),
                (
                    "temperature_2m",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True),
                        db_comment="Hour-end air temperature at 2 m in °C.",
                    ),
                ),
                (
                    "wind_speed_10m",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True),
                        db_comment="Hour-end wind speed at 10 m in m/s.",
                    ),
                ),
                (
                    "request",
                    models.JSONField(db_comment="Credential-free request details and call weight."),
                ),
                (
                    "fetched_at",
                    models.DateTimeField(db_comment="UTC time recorded for the provider request."),
                ),
                (
                    "sha256",
                    models.CharField(
                        db_comment="Hex SHA-256 of the canonical weather values and series key.",
                        max_length=64,
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("latitude", "longitude", "model", "kind", "first_hour", "mode"),
                        name="hostedrun_point_model_kind_hour_mode_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "model__in",
                                [
                                    "icon_global",
                                    "ecmwf_ifs025",
                                    "ecmwf_aifs025_single",
                                    "gfs_global",
                                ],
                            )
                        ),
                        name="hostedrun_model_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("kind__in", ("single_run", "fixed_24h", "fixed_48h"))),
                        name="hostedrun_kind_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("mode__in", ["paid", "free"])),
                        name="hostedrun_mode_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("latitude__range", (-90, 90))),
                        name="hostedrun_latitude_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("longitude__range", (-180, 180))),
                        name="hostedrun_longitude_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("first_hour", models.F("run_time")),
                                ("hour_count", 72),
                                ("kind", "single_run"),
                                ("run_time__isnull", False),
                            ),
                            models.Q(
                                ("hour_count", 24),
                                ("kind__in", ("fixed_24h", "fixed_48h")),
                                ("run_time__isnull", True),
                            ),
                            _connector="OR",
                        ),
                        name="hostedrun_shape_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("kind", "single_run"),
                                django.db.models.lookups.Exact(
                                    django.db.models.functions.math.Mod(
                                        models.Func(
                                            "first_hour",
                                            output_field=models.DecimalField(
                                                decimal_places=6, max_digits=24
                                            ),
                                            template="EXTRACT(EPOCH FROM %(expressions)s)",
                                        ),
                                        21600,
                                        output_field=models.DecimalField(
                                            decimal_places=6, max_digits=24
                                        ),
                                    ),
                                    0,
                                ),
                            ),
                            models.Q(
                                models.Q(("kind", "single_run"), _negated=True),
                                django.db.models.lookups.Exact(
                                    django.db.models.functions.math.Mod(
                                        models.Func(
                                            "first_hour",
                                            output_field=models.DecimalField(
                                                decimal_places=6, max_digits=24
                                            ),
                                            template="EXTRACT(EPOCH FROM %(expressions)s)",
                                        ),
                                        86400,
                                        output_field=models.DecimalField(
                                            decimal_places=6, max_digits=24
                                        ),
                                    ),
                                    0,
                                ),
                            ),
                            _connector="OR",
                        ),
                        name="hostedrun_cycle_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "ghi",
                                    function="cardinality",
                                    output_field=models.IntegerField(),
                                ),
                                models.F("hour_count"),
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "ghi",
                                    function="array_ndims",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "ghi",
                                    models.Value(1),
                                    function="array_lower",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                        ),
                        name="hostedrun_ghi_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dni",
                                    function="cardinality",
                                    output_field=models.IntegerField(),
                                ),
                                models.F("hour_count"),
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dni",
                                    function="array_ndims",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dni",
                                    models.Value(1),
                                    function="array_lower",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                        ),
                        name="hostedrun_dni_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dhi",
                                    function="cardinality",
                                    output_field=models.IntegerField(),
                                ),
                                models.F("hour_count"),
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dhi",
                                    function="array_ndims",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "dhi",
                                    models.Value(1),
                                    function="array_lower",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                        ),
                        name="hostedrun_dhi_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "temperature_2m",
                                    function="cardinality",
                                    output_field=models.IntegerField(),
                                ),
                                models.F("hour_count"),
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "temperature_2m",
                                    function="array_ndims",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "temperature_2m",
                                    models.Value(1),
                                    function="array_lower",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                        ),
                        name="hostedrun_temperature_2m_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "wind_speed_10m",
                                    function="cardinality",
                                    output_field=models.IntegerField(),
                                ),
                                models.F("hour_count"),
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "wind_speed_10m",
                                    function="array_ndims",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                            django.db.models.lookups.Exact(
                                models.Func(
                                    "wind_speed_10m",
                                    models.Value(1),
                                    function="array_lower",
                                    output_field=models.IntegerField(),
                                ),
                                1,
                            ),
                        ),
                        name="hostedrun_wind_speed_10m_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.IContains(
                                django.db.models.functions.comparison.Cast(
                                    "request", models.TextField()
                                ),
                                "apikey",
                            ),
                            _negated=True,
                        ),
                        name="hostedrun_request_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("sha256__regex", "^[0-9a-f]{64}$")),
                        name="hostedrun_sha256_chk",
                    ),
                ],
            },
        ),
        *schema_objects.operations("hosted_weather", "0001_initial"),
    ]
