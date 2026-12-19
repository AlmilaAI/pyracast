from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0034_production_import_job"),
        ("regions", "0013_region_purge_not_before"),
        ("hosted_weather", "0006_weather_acquisition_coordination"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherFeed",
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
                ("contract_sha256", models.CharField(max_length=64)),
                ("timezone", models.CharField(max_length=64)),
                ("opened_at", models.DateTimeField()),
                ("entry_first_day", models.DateField()),
                ("entry_until_day", models.DateField()),
                ("recent_entry_complete_at", models.DateTimeField(null=True)),
                ("entry_complete_at", models.DateTimeField(null=True)),
                ("forward_cursor", models.DateTimeField()),
                ("next_work_at", models.DateTimeField(null=True)),
                ("next_work_tier", models.PositiveSmallIntegerField(null=True)),
                ("entry_limit_reached", models.BooleanField(default=False)),
                ("repair_limit_month", models.DateField(null=True)),
                ("stop_generation", models.PositiveBigIntegerField(default=0)),
                ("stopped_at", models.DateTimeField(null=True)),
                ("last_served_at", models.DateTimeField(null=True)),
                (
                    "pending_attempt_bucket",
                    models.CharField(
                        blank=True,
                        choices=[("entry", "Entry"), ("forward", "Forward"), ("repair", "Repair")],
                        default="",
                        max_length=7,
                    ),
                ),
                ("pending_attempt_token", models.UUIDField(null=True)),
                ("pending_attempt_trial", models.BooleanField(default=False)),
                ("pending_attempt_recheck", models.BooleanField(default=False)),
                ("pending_attempt_prev_trial_at", models.DateTimeField(null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("collecting", "Collecting"),
                            ("stopped", "Stopped"),
                        ],
                        default="active",
                        max_length=10,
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
                ("no_data_count", models.PositiveSmallIntegerField(default=0)),
                ("next_trial_at", models.DateTimeField(null=True)),
                ("next_attempt_at", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherPointRepairAllowance",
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
                ("month", models.DateField()),
                ("calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherPointSpend",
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
                ("entry_calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.RemoveConstraint(
            model_name="weatherhistorysettings",
            name="weatherhistorysettings_load_calls_chk",
        ),
        migrations.RenameField(
            model_name="weatherhistorysettings",
            old_name="calls_per_load",
            new_name="calls_per_point_entry",
        ),
        migrations.AddField(
            model_name="weatherhistoryhold",
            name="access_refused_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherhistoryhold",
            name="refusal_generation",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherhistorysettings",
            name="calls_per_point_repair_month",
            field=models.PositiveIntegerField(default=500),
        ),
        migrations.AddConstraint(
            model_name="weatherhistoryhold",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("access_refused", False), ("access_refused_at__isnull", True)),
                    models.Q(
                        ("access_refused", True),
                        ("access_refused_at__isnull", False),
                        ("refusal_generation__gte", 1),
                    ),
                    _connector="OR",
                ),
                name="weatherhistoryhold_refusal_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("calls_per_point_entry__gte", 1),
                    ("calls_per_point_entry__lte", models.F("calls_per_month")),
                ),
                name="weatherhistorysettings_entry_calls_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("calls_per_point_repair_month__gte", 1),
                    ("calls_per_point_repair_month__lte", models.F("calls_per_month")),
                ),
                name="weatherhistorysettings_repair_calls_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherfeed",
            index=models.Index(
                fields=["mode", "contract_sha256", "status", "next_work_at"],
                name="weatherfeed_sched_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="weatherfeed_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherfeed_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "contract_sha256"),
                name="weatherfeed_point_contract_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="weatherfeed_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("pending_attempt_bucket__in", ["", "entry", "forward", "repair"])
                ),
                name="weatherfeed_pending_attempt_bucket_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("pending_attempt_bucket", ""),
                        ("pending_attempt_prev_trial_at__isnull", True),
                        ("pending_attempt_recheck", False),
                        ("pending_attempt_token__isnull", True),
                        ("pending_attempt_trial", False),
                    ),
                    models.Q(
                        ("pending_attempt_token__isnull", False),
                        models.Q(("pending_attempt_bucket", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_pending_attempt_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("next_work_at__isnull", True),
                        ("status", "stopped"),
                        ("stop_generation__gte", 1),
                        ("stopped_at__isnull", False),
                        models.Q(("stop_reason", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "stopped"), _negated=True),
                        ("stop_reason", ""),
                        ("stopped_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_stop_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry_until_day__gt", models.F("entry_first_day"))),
                name="weatherfeed_entry_span_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_complete_at__isnull", True),
                    ("recent_entry_complete_at__isnull", False),
                    _connector="OR",
                ),
                name="weatherfeed_recent_entry_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("next_work_at__isnull", True), ("next_work_tier__isnull", True)),
                    models.Q(
                        ("next_work_at__isnull", False),
                        ("next_work_tier__in", (0, 1)),
                        ("next_work_tier__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_next_work_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("repair_limit_month__isnull", True),
                    ("repair_limit_month__day", 1),
                    _connector="OR",
                ),
                name="weatherfeed_repair_month_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["active", "collecting", "stopped"])),
                name="weatherfeed_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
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
                name="weatherfeed_stop_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["collecting"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["collecting"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherfeed_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("next_trial_at__isnull", True), ("no_data_count__range", (0, 19))),
                    models.Q(("next_trial_at__isnull", False), ("no_data_count", 20)),
                    _connector="OR",
                ),
                name="weatherfeed_trial_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherpointrepairallowance_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherpointrepairallowance_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "month"),
                name="weatherpointrepairallowance_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointrepairallowance",
            constraint=models.CheckConstraint(
                condition=models.Q(("month__day", 1)), name="weatherpointrepairallowance_month_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherpointspend_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherpointspend_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode"), name="weatherpointspend_key_uniq"
            ),
        ),
        migrations.DeleteModel(
            name="WeatherHistoryLoad",
        ),
    ]
