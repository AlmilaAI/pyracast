import datetime
from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.hosted_weather.models
import pyracast.openmeteo.access
import pyracast.openmeteo.series


def initialize(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    feed = apps.get_model("hosted_weather", "WeatherFeed")
    feed.objects.filter(entry_complete_at__isnull=False).update(entry_remaining_items=0)
    floor = apps.get_model("hosted_weather", "WeatherArchiveFloor")
    start = datetime.datetime(2026, 4, 2, tzinfo=datetime.UTC)
    for model in ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"):
        floor.objects.create(mode="paid", model=model, kind="fixed_24h")
        floor.objects.create(
            mode="paid",
            model=model,
            kind="single_run",
            status="verified",
            floor_utc=start.date(),
            verified_at=start,
            evidence_kind="provider_specification",
            evidence_reference="open-meteo-single-runs-2026-04-02",
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0007_weather_feeds"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherArchiveFloor",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("mode", models.CharField(max_length=4)),
                ("model", models.CharField(max_length=30)),
                ("kind", models.CharField(max_length=10)),
                (
                    "status",
                    models.CharField(
                        choices=[("unverified", "Unverified"), ("verified", "Verified")],
                        default="unverified",
                        max_length=10,
                    ),
                ),
                ("floor_utc", models.DateField(null=True)),
                (
                    "evidence_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("provider_specification", "Provider Specification"),
                            ("archive_audit", "Archive Audit"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
                ("evidence_reference", models.CharField(blank=True, default="", max_length=240)),
                ("verified_at", models.DateTimeField(null=True)),
                ("revision", models.PositiveBigIntegerField(default=1)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherDiscoveryCursor",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False),
                ),
                ("last_key", models.PositiveBigIntegerField(default=0)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherExtensionDay",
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
                ("model", models.CharField(max_length=30)),
                ("kind", models.CharField(max_length=10)),
                ("first_hour", models.DateTimeField()),
                ("day", models.DateField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("awaiting_publication", "Awaiting Publication"),
                            ("transient_failure", "Transient Failure"),
                            ("confirmed_absence", "Confirmed Absence"),
                            ("unusable_stored", "Unusable Stored"),
                            ("conflict_blocked", "Conflict Blocked"),
                            ("request_refused", "Request Refused"),
                            ("withdrawn", "Withdrawn"),
                            ("permanent_gap", "Permanent Gap"),
                            ("resolved", "Resolved"),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    "resolved_contract_sha256",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("recorded_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherExtensionSpan",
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
                ("first_day", models.DateField()),
                ("until_day", models.DateField()),
                ("admitted_at", models.DateTimeField()),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.RemoveConstraint(
            model_name="weatherfeed",
            name="weatherfeed_pending_attempt_chk",
        ),
        migrations.AddField(
            model_name="weatherfeed",
            name="entry_remaining_items",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="weatherfeed",
            name="pending_attempt_is_extension",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_complete_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_failures",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_last_served_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_limit_reached",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_monthly_blocked_month",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_next_attempt_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_next_trial_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_next_work_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_no_data_count",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_repair_limit_month",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_revision",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_status",
            field=models.CharField(
                choices=[("active", "Active"), ("stopped", "Stopped")],
                default="active",
                max_length=10,
            ),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_stop_generation",
            field=models.PositiveBigIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_stop_reason",
            field=models.CharField(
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
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_stopped_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddIndex(
            model_name="weatherpointspend",
            index=models.Index(
                fields=["mode", "extension_status", "extension_next_work_at"],
                name="weatherpointspend_ext_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_complete_at__isnull", True),
                    ("entry_remaining_items", 0),
                    _connector="OR",
                ),
                name="weatherfeed_entry_rem_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("pending_attempt_is_extension", False),
                    ("pending_attempt_bucket__in", ("entry", "repair")),
                    _connector="OR",
                ),
                name="weatherfeed_ext_bucket_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherfeed",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("pending_attempt_bucket", ""),
                        ("pending_attempt_is_extension", False),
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
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(("extension_status__in", ["active", "stopped"])),
                name="weatherpointspend_extension_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "extension_stop_reason__in",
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
                name="weatherpointspend_extension_stop_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("extension_status", "active"),
                        ("extension_stop_reason", ""),
                        ("extension_stopped_at__isnull", True),
                    ),
                    models.Q(
                        ("extension_next_work_at__isnull", True),
                        ("extension_status", "stopped"),
                        ("extension_stop_generation__gte", 1),
                        ("extension_stopped_at__isnull", False),
                        models.Q(("extension_stop_reason", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherpointspend_ext_stop_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("extension_next_trial_at__isnull", True),
                        ("extension_no_data_count__lt", 20),
                    ),
                    models.Q(
                        ("extension_next_trial_at__isnull", False), ("extension_no_data_count", 20)
                    ),
                    _connector="OR",
                ),
                name="weatherpointspend_ext_trial_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(("extension_monthly_blocked_month__day", 1)),
                name="weatherpointspend_ext_mon_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(("extension_repair_limit_month__day", 1)),
                name="weatherpointspend_ext_rep_mon_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpointspend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("extension_complete_at__isnull", True),
                    ("extension_revision__gte", 1),
                    _connector="OR",
                ),
                name="weatherpointspend_ext_done_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.UniqueConstraint(
                fields=("mode", "model", "kind"), name="weatherarchivefloor_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind__in", ("fixed_24h", "single_run")),
                    (
                        "mode__in",
                        (
                            pyracast.openmeteo.access.Mode["PAID"],
                            pyracast.openmeteo.access.Mode["FREE"],
                        ),
                    ),
                    (
                        "model__in",
                        (
                            pyracast.openmeteo.series.Model["ICON_GLOBAL"],
                            pyracast.openmeteo.series.Model["ECMWF_IFS025"],
                            pyracast.openmeteo.series.Model["ECMWF_AIFS025_SINGLE"],
                            pyracast.openmeteo.series.Model["GFS_GLOBAL"],
                        ),
                    ),
                ),
                name="weatherarchivefloor_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["unverified", "verified"])),
                name="weatherarchivefloor_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("evidence_kind__in", ["", "provider_specification", "archive_audit"])
                ),
                name="weatherarchivefloor_evidence_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gte", 1)), name="weatherarchivefloor_rev_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("evidence_kind", ""),
                        ("evidence_reference", ""),
                        ("floor_utc__isnull", True),
                        ("status", "unverified"),
                        ("verified_at__isnull", True),
                    ),
                    models.Q(
                        ("evidence_reference__regex", "\\S"),
                        ("floor_utc__isnull", False),
                        ("status", "verified"),
                        ("verified_at__isnull", False),
                        models.Q(("evidence_kind", ""), _negated=True),
                        models.Q(
                            models.Q(
                                ("floor_utc__gte", datetime.date(2026, 4, 2)),
                                ("kind", "single_run"),
                            ),
                            models.Q(
                                ("floor_utc__lte", datetime.date(2026, 4, 4)), ("kind", "fixed_24h")
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="weatherarchivefloor_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherdiscoverycursor",
            constraint=models.CheckConstraint(
                condition=models.Q(("id", 1)), name="weatherdiscoverycursor_one_chk"
            ),
        ),
        migrations.AddField(
            model_name="weatherextensionday",
            name="last_attempt",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="hosted_weather.weatherpurchaseattempt",
            ),
        ),
        migrations.AddField(
            model_name="weatherextensionday",
            name="resolved_run",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="hosted_weather.hostedrun",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherextensionspan",
            index=models.Index(
                fields=["latitude", "longitude", "mode"], name="weatherextensionspan_key_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionspan",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherextensionspan_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionspan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherextensionspan_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionspan",
            constraint=models.CheckConstraint(
                condition=models.Q(("until_day__gt", models.F("first_day"))),
                name="weatherextensionspan_span_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionspan",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                expressions=[
                    ("latitude", "="),
                    ("longitude", "="),
                    ("mode", "="),
                    (
                        pyracast.hosted_weather.models.DateRange(
                            "first_day",
                            "until_day",
                            django.contrib.postgres.fields.ranges.RangeBoundary(),
                        ),
                        "&&",
                    ),
                ],
                name="weatherextensionspan_span_excl",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherextensionday",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "status"],
                name="weatherextensionday_pt_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherextensionday_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="weatherextensionday_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "awaiting_publication",
                            "transient_failure",
                            "confirmed_absence",
                            "unusable_stored",
                            "conflict_blocked",
                            "request_refused",
                            "withdrawn",
                            "permanent_gap",
                            "resolved",
                        ],
                    )
                ),
                name="weatherextensionday_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("kind__in", ("fixed_24h", "single_run")),
                    (
                        "model__in",
                        (
                            pyracast.openmeteo.series.Model["ICON_GLOBAL"],
                            pyracast.openmeteo.series.Model["ECMWF_IFS025"],
                            pyracast.openmeteo.series.Model["ECMWF_AIFS025_SINGLE"],
                            pyracast.openmeteo.series.Model["GFS_GLOBAL"],
                        ),
                    ),
                ),
                name="weatherextensionday_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "model", "kind", "first_hour", "day"),
                name="weatherextensionday_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("resolved_at__isnull", False),
                        ("resolved_contract_sha256__regex", "^[0-9a-f]{64}$"),
                        ("resolved_run__isnull", False),
                        ("status", "resolved"),
                    ),
                    models.Q(
                        models.Q(("status", "resolved"), _negated=True),
                        ("resolved_at__isnull", True),
                        ("resolved_contract_sha256", ""),
                        ("resolved_run__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="weatherextensionday_res_chk",
            ),
        ),
        migrations.RunPython(initialize, migrations.RunPython.noop),
    ]
