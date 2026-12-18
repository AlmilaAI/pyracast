from typing import ClassVar

import django.contrib.postgres.fields
import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import stored_rows


def seed_settings(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    database = schema_editor.connection.alias
    stored_rows(apps, schema_editor, "hosted_weather.WeatherHistorySettings").create(
        key=1, calls_per_load=2_500, calls_per_month=10_000
    )
    apps.get_registered_model("hosted_weather", "WeatherHistoryHold")._default_manager.using(
        database
    ).create(key=1)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0002_hostedrun_version"),
        ("plants", "0019_declaration"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherHistoryLoad",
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
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="weather_history_loads",
                        to="plants.plant",
                    ),
                ),
                ("region_revision", models.PositiveIntegerField()),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("first_day", models.DateField()),
                ("until", models.DateTimeField()),
                (
                    "production_days",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.DateField(), default=list
                    ),
                ),
                ("planned", models.PositiveIntegerField()),
                ("calls", models.PositiveIntegerField(default=0)),
                ("set_aside", models.JSONField(default=dict)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("queued", "Queued"),
                            ("loading", "Loading"),
                            ("limit", "Limit"),
                            ("stopped", "Stopped"),
                            ("finished", "Finished"),
                            ("cancelled", "Cancelled"),
                        ],
                        default="queued",
                        max_length=9,
                    ),
                ),
                (
                    "stop_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("provider_unavailable", "Provider Unavailable"),
                            ("request_refused", "Request Refused"),
                            ("unreadable_response", "Unreadable Response"),
                            ("provider_run_empty", "Provider Run Empty"),
                            ("processing_failed", "Processing Failed"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
                ("failures", models.PositiveSmallIntegerField(default=0)),
                ("next_attempt_at", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("fenced_token", models.UUIDField(null=True)),
                ("fenced_until", models.DateTimeField(null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("created_at", models.DateTimeField()),
                ("finished_at", models.DateTimeField(null=True)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(
                            ("status__in", ("queued", "loading", "limit", "stopped"))
                        ),
                        fields=("plant",),
                        name="weatherhistoryload_open_plant_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "status__in",
                                ["queued", "loading", "limit", "stopped", "finished", "cancelled"],
                            )
                        ),
                        name="weatherhistoryload_status_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "stop_reason__in",
                                [
                                    "",
                                    "provider_unavailable",
                                    "request_refused",
                                    "unreadable_response",
                                    "provider_run_empty",
                                    "processing_failed",
                                ],
                            )
                        ),
                        name="weatherhistoryload_stop_reason_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lease_expires_at__isnull", False),
                                ("lease_token__isnull", False),
                                ("status__in", ["loading"]),
                            ),
                            models.Q(
                                ("lease_expires_at__isnull", True),
                                ("lease_token__isnull", True),
                                models.Q(("status__in", ["loading"]), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="weatherhistoryload_lease_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("fenced_token__isnull", True), ("fenced_until__isnull", True)
                            ),
                            models.Q(
                                ("fenced_token__isnull", False),
                                ("fenced_until__isnull", False),
                                ("status", "cancelled"),
                            ),
                            _connector="OR",
                        ),
                        name="weatherhistoryload_fenced_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("mode__in", ["paid", "free"])),
                        name="weatherhistoryload_mode_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                        ),
                        name="weatherhistoryload_point_chk",
                    ),
                ],
                "indexes": [],
            },
        ),
        migrations.CreateModel(
            name="HostedRunAbsence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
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
                        max_length=30,
                    ),
                ),
                ("kind", models.CharField(choices=[("single_run", "single_run")], max_length=10)),
                ("first_hour", models.DateTimeField()),
                ("recorded_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("latitude", "longitude", "mode", "model", "kind", "first_hour"),
                        name="hostedrunabsence_key_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("kind", "single_run")), name="hostedrunabsence_kind_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("mode__in", ["paid", "free"])),
                        name="hostedrunabsence_mode_chk",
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
                        name="hostedrunabsence_model_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                        ),
                        name="hostedrunabsence_point_chk",
                    ),
                ],
                "indexes": [],
            },
        ),
        migrations.CreateModel(
            name="WeatherHistoryAllowance",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("month", models.DateField(unique=True)),
                ("calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("month__day", 1)),
                        name="weatherhistoryallowance_month_chk",
                    )
                ],
                "indexes": [],
            },
        ),
        migrations.CreateModel(
            name="WeatherHistoryHold",
            fields=[
                (
                    "key",
                    models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False),
                ),
                ("until", models.DateTimeField(null=True)),
                ("access_refused", models.BooleanField(default=False)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("key", 1)), name="weatherhistoryhold_key_chk"
                    )
                ],
                "indexes": [],
            },
        ),
        migrations.CreateModel(
            name="WeatherHistorySettings",
            fields=[
                (
                    "key",
                    models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False),
                ),
                ("calls_per_load", models.PositiveIntegerField(default=2500)),
                ("calls_per_month", models.PositiveIntegerField(default=10000)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("key", 1)), name="weatherhistorysettings_key_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("calls_per_load__gte", 1),
                            ("calls_per_load__lte", models.F("calls_per_month")),
                        ),
                        name="weatherhistorysettings_load_calls_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("calls_per_month__range", (1, 1000000))),
                        name="weatherhistorysettings_month_calls_chk",
                    ),
                ],
                "indexes": [],
            },
        ),
        migrations.RunPython(seed_settings, migrations.RunPython.noop),
    ]
