import datetime
from decimal import Decimal
from typing import Any, ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.math
import django.db.models.lookups
import django.utils.timezone
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

import pyracast.db
import pyracast.hosted_weather.models
from pyracast.db import stored_rows


def seed_settings(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "hosted_weather.WeatherHistorySettings").create(
        key=1,
        calls_per_point_entry=2_500,
        calls_per_point_repair_month=500,
        calls_per_month=10_000,
        monthly_guard_review="seeded_default",
    )


def seed_archive_floors(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    floors = stored_rows(apps, schema_editor, "hosted_weather.WeatherArchiveFloor")
    start = datetime.datetime(2026, 4, 2, tzinfo=datetime.UTC)
    for model in ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"):
        floors.create(mode="paid", model=model, kind="fixed_24h")
        floors.create(
            mode="paid",
            model=model,
            kind="single_run",
            status="verified",
            floor_utc=start.date(),
            verified_at=start,
            evidence_kind="provider_specification",
            evidence_reference="open-meteo-single-runs-2026-04-02",
        )


WEIGHT_RULES = {"base_variables": 10, "base_hours": 336}
# Each way to the weather with its first terms; only the paid one waits for a check of its account.
ROADS: dict[str, dict[str, Any]] = {
    "paid": {
        "verified": False,
        "reset_kind": "unverified",
        "monthly_allowance": 5_000_000,
        "max_processing_slots": 2,
        "max_pending_queue": 256,
        "weight_rules": WEIGHT_RULES,
    },
    "free": {
        "verified": True,
        "reset_kind": "rolling_free",
        "max_processing_slots": 1,
        "max_pending_queue": 5,
        "free_per_minute": 600,
        "free_per_hour": 5_000,
        "free_per_day": 10_000,
        "weight_rules": WEIGHT_RULES,
    },
    "store": {"verified": True, "reset_kind": "rolling_free"},
    "dwd": {"verified": True, "reset_kind": "rolling_free"},
}


def open_roads(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = django.utils.timezone.now()
    services = stored_rows(apps, schema_editor, "hosted_weather.WeatherService")
    terms = stored_rows(apps, schema_editor, "hosted_weather.WeatherTerms")
    for mode, first in ROADS.items():
        service = services.create(
            mode=mode, unverified_opening_weight=100_000 if mode == "paid" else None
        )
        service.active_terms = terms.create(
            service=service, version=1, recorded_at=now, effective_from=now, **first
        )
        service.save(using=schema_editor.connection.alias, update_fields=("active_terms",))


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("accounts", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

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
                (
                    "version",
                    models.PositiveSmallIntegerField(
                        db_comment="Acquisition version in order of storage, starting at one.",
                        default=1,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="HostedRunRecheck",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("contract_sha256", models.CharField(max_length=64)),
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
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("single_run", "single_run"),
                            ("fixed_24h", "fixed_24h"),
                            ("fixed_48h", "fixed_48h"),
                        ],
                        max_length=10,
                    ),
                ),
                ("first_hour", models.DateTimeField()),
                ("recorded_at", models.DateTimeField(null=True)),
                (
                    "cause",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("withdrawn_repair", "Withdrawn Repair"),
                            ("mature_confirmed_absence", "Mature Confirmed Absence"),
                            ("mature_unusable_stored", "Mature Unusable Stored"),
                            ("young_deferral", "Young Deferral"),
                            ("legacy_ambiguous_recheck", "Legacy Ambiguous Recheck"),
                        ],
                        default="",
                        max_length=28,
                    ),
                ),
                ("due_at", models.DateTimeField(null=True)),
                ("retry_after_until", models.DateTimeField(null=True)),
                ("recovery_observed_at", models.DateTimeField(null=True)),
                ("last_confirmed_fetched_at", models.DateTimeField(null=True)),
                ("last_validated_generation", models.PositiveIntegerField(default=0)),
                (
                    "last_validated_outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("withdrawn_repeat", "Withdrawn Repeat"),
                            ("stored_usable", "Stored Usable"),
                            ("stored_unusable", "Stored Unusable"),
                            ("reused_equal", "Reused Equal"),
                            ("slot_blocked", "Slot Blocked"),
                            ("withheld_conflict", "Withheld Conflict"),
                            ("fixed_conflict_retained", "Fixed Conflict Retained"),
                            ("explicit_empty", "Explicit Empty"),
                            ("verified_absence", "Verified Absence"),
                            ("unsupported_request", "Unsupported Request"),
                            ("malformed_response", "Malformed Response"),
                            ("access_refused", "Access Refused"),
                            ("authentication_failed", "Authentication Failed"),
                            ("quota_exceeded", "Quota Exceeded"),
                            ("unknown_denial", "Unknown Denial"),
                            ("rate_limited", "Rate Limited"),
                            ("transient_failure", "Transient Failure"),
                        ],
                        default="",
                        max_length=28,
                    ),
                ),
                ("last_attempted_version", models.PositiveSmallIntegerField(null=True)),
                ("next_generation", models.PositiveIntegerField(default=1)),
                ("active_claim_token", models.UUIDField(null=True)),
                ("active_claim_expires_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="MorningOpportunity",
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
                ("feed_contract_sha256", models.CharField(max_length=64)),
                ("timezone", models.CharField(max_length=64)),
                ("reference_at", models.DateTimeField()),
                ("check_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("sealed", "Sealed"),
                            ("superseded", "Superseded"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("attempts", models.PositiveIntegerField(default=0)),
                ("paid_budget_spent", models.BooleanField(default=False)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("started_at", models.DateTimeField(null=True)),
                ("snapshot_at", models.DateTimeField(null=True)),
                ("sealed_at", models.DateTimeField(null=True)),
                ("weather_ids", models.JSONField(null=True)),
                ("runs", models.JSONField(null=True)),
                ("outcomes", models.JSONField(null=True)),
                ("key_refused", models.BooleanField(default=False)),
                ("blocked_until", models.DateTimeField(null=True)),
                ("all_gates_settled", models.BooleanField(null=True)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="SatelliteLightDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("utc_date", models.DateField()),
                ("ghi_wm2", models.JSONField()),
                ("cell_latitude", models.FloatField()),
                ("cell_longitude", models.FloatField()),
                ("request", models.JSONField()),
                ("fetched_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="WeatherPurchaseAttempt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("token", models.UUIDField(unique=True)),
                ("generation", models.PositiveIntegerField()),
                ("target_version", models.PositiveSmallIntegerField()),
                (
                    "buyer",
                    models.CharField(
                        choices=[("history", "History"), ("morning", "Morning")], max_length=10
                    ),
                ),
                (
                    "purpose",
                    models.CharField(
                        choices=[
                            ("initial", "Initial"),
                            ("repair", "Repair"),
                            ("recheck", "Recheck"),
                            ("fallback", "Fallback"),
                        ],
                        max_length=10,
                    ),
                ),
                ("opportunity_at", models.DateTimeField()),
                ("slot_at", models.DateTimeField(null=True)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("reserved", "Reserved"),
                            ("armed", "Armed"),
                            ("expired_in_flight", "Expired In Flight"),
                            ("settled", "Settled"),
                            ("cancelled_unsent", "Cancelled Unsent"),
                            ("abandoned_unsent", "Abandoned Unsent"),
                        ],
                        max_length=20,
                    ),
                ),
                ("reserved_at", models.DateTimeField()),
                ("claim_expires_at", models.DateTimeField()),
                ("armed_at", models.DateTimeField(null=True)),
                ("expired_at", models.DateTimeField(null=True)),
                ("received_at", models.DateTimeField(null=True)),
                ("settled_at", models.DateTimeField(null=True)),
                ("debit_month", models.DateField(null=True)),
                ("charge_refunded_at", models.DateTimeField(null=True)),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("withdrawn_repeat", "Withdrawn Repeat"),
                            ("stored_usable", "Stored Usable"),
                            ("stored_unusable", "Stored Unusable"),
                            ("reused_equal", "Reused Equal"),
                            ("slot_blocked", "Slot Blocked"),
                            ("withheld_conflict", "Withheld Conflict"),
                            ("fixed_conflict_retained", "Fixed Conflict Retained"),
                            ("explicit_empty", "Explicit Empty"),
                            ("verified_absence", "Verified Absence"),
                            ("unsupported_request", "Unsupported Request"),
                            ("malformed_response", "Malformed Response"),
                            ("access_refused", "Access Refused"),
                            ("authentication_failed", "Authentication Failed"),
                            ("quota_exceeded", "Quota Exceeded"),
                            ("unknown_denial", "Unknown Denial"),
                            ("rate_limited", "Rate Limited"),
                            ("transient_failure", "Transient Failure"),
                        ],
                        default="",
                        max_length=28,
                    ),
                ),
                (
                    "refusal_reason_class",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("non_400_refusal", "non_400_refusal"),
                            ("missing_error_payload", "missing_error_payload"),
                            ("endpoint_unverified", "endpoint_unverified"),
                            ("literal_mismatch", "literal_mismatch"),
                            ("domain_mismatch", "domain_mismatch"),
                            ("run_mismatch", "run_mismatch"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
                ("retry_after_until", models.DateTimeField(null=True)),
                (
                    "quality_decision",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("withdrawn_repeat", "Withdrawn Repeat"),
                            ("admitted", "Admitted"),
                            ("reused_equal", "Reused Equal"),
                            ("strict_coverage_gain", "Strict Coverage Gain"),
                            ("withheld_conflict", "Withheld Conflict"),
                            ("fixed_conflict_retained", "Fixed Conflict Retained"),
                            ("slot_blocked", "Slot Blocked"),
                        ],
                        default="",
                        max_length=24,
                    ),
                ),
            ],
        ),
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
                ("entry_remaining_items", models.PositiveIntegerField(null=True)),
                ("pending_attempt_is_extension", models.BooleanField(default=False)),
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
            name="WeatherGridChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("detected_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="WeatherHistorySettings",
            fields=[
                (
                    "monthly_guard_review",
                    models.CharField(
                        choices=[
                            ("seeded_default", "Seeded"),
                            ("deliberate_lower", "Deliberate"),
                            ("pending_review", "Pending"),
                            ("reviewed", "Reviewed"),
                        ],
                        default="seeded_default",
                        max_length=20,
                    ),
                ),
                (
                    "key",
                    models.PositiveSmallIntegerField(default=1, primary_key=True, serialize=False),
                ),
                ("calls_per_point_repair_month", models.PositiveIntegerField(default=500)),
                ("calls_per_point_entry", models.PositiveIntegerField(default=2500)),
                ("calls_per_month", models.PositiveIntegerField(default=10000)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherIncident",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[
                            ("quota_exceeded", "Quota"),
                            ("authentication_failed", "Auth"),
                            ("unknown_denial", "Denial"),
                            ("pricing_underestimated", "Price"),
                            ("endpoint_refused", "Endpoint"),
                            ("contract_refused", "Contract"),
                            ("point_model_refused", "Point"),
                        ],
                        max_length=32,
                    ),
                ),
                ("scope", models.CharField(max_length=32)),
                ("scope_key", models.CharField(max_length=160)),
                ("credential_generation", models.PositiveIntegerField(null=True)),
                ("endpoint", models.CharField(blank=True, max_length=16)),
                ("exchange_kind", models.CharField(blank=True, max_length=16)),
                ("contract_sha256", models.CharField(blank=True, max_length=64)),
                ("point_latitude", models.DecimalField(decimal_places=2, max_digits=5, null=True)),
                ("point_longitude", models.DecimalField(decimal_places=2, max_digits=5, null=True)),
                ("model", models.CharField(blank=True, max_length=48)),
                (
                    "observed_weight",
                    models.DecimalField(decimal_places=4, default=None, max_digits=16, null=True),
                ),
                ("site_scoped_origin", models.BooleanField(default=False)),
                ("generation", models.PositiveBigIntegerField()),
                ("status", models.CharField(default="open", max_length=12)),
                ("opened_at", models.DateTimeField()),
                ("last_observed_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
                ("resolution_evidence_kind", models.CharField(blank=True, max_length=40)),
                ("resolution_reference", models.CharField(blank=True, max_length=200)),
                ("resolution_evidence_at", models.DateTimeField(null=True)),
                ("remedy_note", models.CharField(blank=True, max_length=300)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherPeriod",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("opening_calls", models.PositiveIntegerField(default=0)),
                (
                    "opening_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                (
                    "opening_lag_buffer",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                ("opening_verified", models.BooleanField(default=False)),
                ("opening_evidence_at", models.DateTimeField(null=True)),
                ("opening_reference", models.CharField(blank=True, max_length=200)),
                ("ops_calls", models.PositiveIntegerField(default=0)),
                (
                    "ops_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                (
                    "ops_reported_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                ("non_ops_calls", models.PositiveIntegerField(default=0)),
                (
                    "non_ops_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                (
                    "non_ops_reported_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                ("ambiguous_calls", models.PositiveIntegerField(default=0)),
                (
                    "ambiguous_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
            ],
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
                ("extension_revision", models.PositiveBigIntegerField(default=0)),
                (
                    "extension_status",
                    models.CharField(
                        choices=[("active", "Active"), ("stopped", "Stopped")],
                        default="active",
                        max_length=10,
                    ),
                ),
                (
                    "extension_stop_reason",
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
                ("extension_stop_generation", models.PositiveBigIntegerField(default=0)),
                ("extension_stopped_at", models.DateTimeField(null=True)),
                ("extension_failures", models.PositiveSmallIntegerField(default=0)),
                ("extension_no_data_count", models.PositiveSmallIntegerField(default=0)),
                ("extension_next_trial_at", models.DateTimeField(null=True)),
                ("extension_next_attempt_at", models.DateTimeField(null=True)),
                ("extension_next_work_at", models.DateTimeField(null=True)),
                ("extension_last_served_at", models.DateTimeField(null=True)),
                ("extension_limit_reached", models.BooleanField(default=False)),
                ("extension_monthly_blocked_month", models.DateField(null=True)),
                ("extension_repair_limit_month", models.DateField(null=True)),
                ("extension_complete_at", models.DateTimeField(null=True)),
                ("entry_calls", models.PositiveIntegerField(default=0)),
            ],
            options={
                "abstract": False,
            },
        ),
        migrations.CreateModel(
            name="WeatherReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("token", models.UUIDField(unique=True)),
                ("credential_generation", models.PositiveIntegerField()),
                ("utc_date", models.DateField()),
                (
                    "usage_class",
                    models.CharField(
                        choices=[
                            ("history_entry", "Entry"),
                            ("history_repair", "Repair"),
                            ("history_forward", "Forward"),
                            ("morning", "Morning"),
                            ("satellite", "Satellite"),
                            ("satellite_backfill", "Satellite Backfill"),
                            ("diagnostic", "Diagnostic"),
                        ],
                        max_length=20,
                    ),
                ),
                ("purpose", models.CharField(max_length=24)),
                ("endpoint", models.CharField(max_length=16)),
                ("exchange_kind", models.CharField(max_length=16)),
                ("site_scoped", models.BooleanField(default=False)),
                ("point_latitude", models.DecimalField(decimal_places=2, max_digits=5, null=True)),
                ("point_longitude", models.DecimalField(decimal_places=2, max_digits=5, null=True)),
                ("point_mode", models.CharField(blank=True, max_length=4)),
                (
                    "charge_bucket",
                    models.CharField(
                        blank=True,
                        choices=[("entry", "Entry"), ("forward", "Forward"), ("repair", "Repair")],
                        max_length=12,
                    ),
                ),
                ("debit_month", models.DateField(null=True)),
                (
                    "estimated_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                (
                    "reported_weight",
                    models.DecimalField(decimal_places=4, default=None, max_digits=16, null=True),
                ),
                (
                    "billed_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                ("reported_cost_status", models.CharField(default="unreported", max_length=20)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("reserved", "Reserved"),
                            ("armed", "Armed"),
                            ("expired_in_flight", "Expired In Flight"),
                            ("settled", "Settled"),
                            ("cancelled_unsent", "Cancelled Unsent"),
                            ("abandoned_unsent", "Abandoned Unsent"),
                        ],
                        default="reserved",
                        max_length=20,
                    ),
                ),
                ("possible_transmission", models.BooleanField(default=False)),
                ("outcome", models.CharField(blank=True, max_length=64)),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                ("processing_released", models.BooleanField(default=False)),
                ("charge_refunded", models.BooleanField(default=False)),
                ("weight_reconciled", models.BooleanField(default=False)),
                ("reserved_at", models.DateTimeField(null=True)),
                ("expires_at", models.DateTimeField(null=True)),
                ("armed_at", models.DateTimeField(null=True)),
                ("processing_released_at", models.DateTimeField(null=True)),
                ("settled_at", models.DateTimeField(null=True)),
                ("refunded_at", models.DateTimeField(null=True)),
                ("weight_reconciled_at", models.DateTimeField(null=True)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherService",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "mode",
                    models.CharField(
                        choices=[
                            ("paid", "paid"),
                            ("dwd", "dwd"),
                            ("store", "store"),
                            ("free", "free"),
                        ],
                        max_length=5,
                        unique=True,
                    ),
                ),
                ("credential_generation", models.PositiveIntegerField(default=1)),
                ("credential_fingerprint", models.CharField(blank=True, max_length=64)),
                ("credential_deployment_ref", models.CharField(blank=True, max_length=120)),
                ("credential_attested_at", models.DateTimeField(null=True)),
                ("admission_paused", models.BooleanField(default=False)),
                ("rate_limited_until", models.DateTimeField(null=True)),
                (
                    "unverified_opening_weight",
                    models.DecimalField(decimal_places=4, default=None, max_digits=16, null=True),
                ),
                ("incident_sequence", models.PositiveBigIntegerField(default=0)),
                ("revision", models.PositiveBigIntegerField(default=1)),
            ],
        ),
        migrations.CreateModel(
            name="WeatherTerms",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("version", models.PositiveIntegerField()),
                (
                    "monthly_allowance",
                    models.DecimalField(decimal_places=4, default=None, max_digits=16, null=True),
                ),
                (
                    "operations_reserve_fraction",
                    models.DecimalField(decimal_places=4, default=Decimal("0.2000"), max_digits=5),
                ),
                (
                    "reset_kind",
                    models.CharField(
                        choices=[
                            ("unverified", "Unknown"),
                            ("subscription_day", "Subscription"),
                            ("utc_month", "Month"),
                            ("rolling_free", "Free"),
                        ],
                        max_length=20,
                    ),
                ),
                ("reset_day", models.PositiveSmallIntegerField(null=True)),
                ("reset_hour_utc", models.PositiveSmallIntegerField(null=True)),
                ("reset_timezone", models.CharField(default="UTC", max_length=64)),
                ("max_processing_slots", models.PositiveSmallIntegerField(default=2)),
                ("max_pending_queue", models.PositiveIntegerField(default=256)),
                ("free_per_minute", models.PositiveIntegerField(null=True)),
                ("free_per_hour", models.PositiveIntegerField(null=True)),
                ("free_per_day", models.PositiveIntegerField(null=True)),
                ("weight_rules", models.JSONField(default=dict)),
                ("verified", models.BooleanField(default=False)),
                ("evidence_reference", models.CharField(blank=True, max_length=200)),
                ("effective_from", models.DateTimeField()),
                ("recorded_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="WeatherUsage",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("utc_date", models.DateField()),
                (
                    "usage_class",
                    models.CharField(
                        choices=[
                            ("history_entry", "Entry"),
                            ("history_repair", "Repair"),
                            ("history_forward", "Forward"),
                            ("morning", "Morning"),
                            ("satellite", "Satellite"),
                            ("satellite_backfill", "Satellite Backfill"),
                            ("diagnostic", "Diagnostic"),
                        ],
                        max_length=20,
                    ),
                ),
                ("calls", models.PositiveIntegerField(default=0)),
                (
                    "billed_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                (
                    "reported_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
                ("ambiguous_calls", models.PositiveIntegerField(default=0)),
                (
                    "ambiguous_weight",
                    models.DecimalField(decimal_places=4, default=Decimal("0"), max_digits=16),
                ),
            ],
        ),
        migrations.CreateModel(
            name="HostedRunAvailability",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        primary_key=True,
                        related_name="availability",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("available_at", models.DateTimeField(db_index=True)),
            ],
        ),
        migrations.CreateModel(
            name="HostedRunEvidence",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        primary_key=True,
                        related_name="evidence",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("contract_version", models.PositiveSmallIntegerField()),
                ("contract_sha256", models.CharField(db_index=True, max_length=64)),
                ("contract", models.JSONField()),
                ("domain_evidence", models.JSONField()),
                ("provenance_sha256", models.CharField(max_length=64)),
                ("received_at", models.DateTimeField(null=True)),
                ("legacy", models.BooleanField(default=False)),
                ("ghi_mask", models.CharField(max_length=18)),
                ("dni_mask", models.CharField(max_length=18)),
                ("dhi_mask", models.CharField(max_length=18)),
                ("temperature_2m_mask", models.CharField(max_length=18)),
                ("wind_speed_10m_mask", models.CharField(max_length=18)),
            ],
        ),
        migrations.CreateModel(
            name="HostedRunWithdrawal",
            fields=[
                (
                    "run",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="withdrawal",
                        serialize=False,
                        to="hosted_weather.hostedrun",
                    ),
                ),
                ("withdrawn_at", models.DateTimeField(db_index=True)),
                ("reason", models.CharField(max_length=500)),
                (
                    "replacement_state",
                    models.CharField(
                        choices=[
                            ("repair_queued", "Repair Queued"),
                            ("covered_by_other_version", "Covered"),
                            ("explicit_gap_fixed_lead", "Fixed"),
                            ("explicit_gap_archive_boundary", "Archive"),
                            ("explicit_gap_no_feed", "No Feed"),
                        ],
                        max_length=32,
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="hostedrun",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "first_hour"],
                name="hostedrun_point_mode_hour_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "model", "kind", "first_hour", "mode", "version"),
                name="hostedrun_point_model_kind_hour_mode_version_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("version__gte", 1),
                    models.Q(("kind", "single_run"), ("version", 1), _connector="OR"),
                ),
                name="hostedrun_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "model__in",
                        ["icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"],
                    )
                ),
                name="hostedrun_model_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ("single_run", "fixed_24h", "fixed_48h"))),
                name="hostedrun_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="hostedrun_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("latitude__range", (-90, 90))), name="hostedrun_latitude_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("longitude__range", (-180, 180))),
                name="hostedrun_longitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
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
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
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
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
                            ),
                            0,
                        ),
                    ),
                    _connector="OR",
                ),
                name="hostedrun_cycle_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "ghi", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "ghi", function="array_ndims", output_field=models.IntegerField()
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dni", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dni", function="array_ndims", output_field=models.IntegerField()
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dhi", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dhi", function="array_ndims", output_field=models.IntegerField()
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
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
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast("request", models.TextField()),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="hostedrun_request_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("sha256__regex", "^[0-9a-f]{64}$")), name="hostedrun_sha256_chk"
            ),
        ),
        migrations.AddIndex(
            model_name="hostedrunrecheck",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "due_at"],
                name="hostedrunrecheck_point_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "cause__in",
                        [
                            "",
                            "withdrawn_repair",
                            "mature_confirmed_absence",
                            "mature_unusable_stored",
                            "young_deferral",
                            "legacy_ambiguous_recheck",
                        ],
                    )
                ),
                name="hostedrunrecheck_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_validated_outcome__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "stored_usable",
                            "stored_unusable",
                            "reused_equal",
                            "slot_blocked",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "explicit_empty",
                            "verified_absence",
                            "unsupported_request",
                            "malformed_response",
                            "access_refused",
                            "authentication_failed",
                            "quota_exceeded",
                            "unknown_denial",
                            "rate_limited",
                            "transient_failure",
                        ],
                    )
                ),
                name="hostedrunrecheck_last_validated_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("cause", ""), ("due_at__isnull", True)),
                    models.Q(models.Q(("cause", ""), _negated=True), ("due_at__isnull", False)),
                    _connector="OR",
                ),
                name="hostedrunrecheck_due_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("active_claim_expires_at__isnull", True),
                        ("active_claim_token__isnull", True),
                    ),
                    models.Q(
                        ("active_claim_expires_at__isnull", False),
                        ("active_claim_token__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="hostedrunrecheck_claim_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(("last_attempted_version__gte", 1), ("next_generation__gte", 1)),
                name="hostedrunrecheck_generation_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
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
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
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
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
                            ),
                            0,
                        ),
                    ),
                    _connector="OR",
                ),
                name="hostedrunrecheck_cycle_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunrecheck_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.UniqueConstraint(
                fields=(
                    "latitude",
                    "longitude",
                    "mode",
                    "model",
                    "kind",
                    "first_hour",
                    "contract_sha256",
                ),
                name="hostedrunrecheck_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ("single_run", "fixed_24h", "fixed_48h"))),
                name="hostedrunrecheck_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="hostedrunrecheck_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "model__in",
                        ["icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"],
                    )
                ),
                name="hostedrunrecheck_model_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="hostedrunrecheck_point_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="morningopportunity",
            index=models.Index(
                fields=["status", "available_at"], name="morningopportunity_due_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="morningopportunity",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "feed_contract_sha256", "reference_at"],
                name="morningopportunity_ref_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="morningopportunity_mode_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="morningopportunity_point_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.UniqueConstraint(
                fields=(
                    "latitude",
                    "longitude",
                    "mode",
                    "feed_contract_sha256",
                    "reference_at",
                    "check_at",
                ),
                name="morningopportunity_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["pending", "running", "sealed", "superseded"])),
                name="morningopportunity_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(("feed_contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="morningopportunity_feed_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["running"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["running"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="morningopportunity_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("available_at", models.F("check_at")),
                    ("check_at__lte", models.F("started_at")),
                    ("reference_at__lte", models.F("check_at")),
                    ("snapshot_at__lte", models.F("sealed_at")),
                    ("started_at__lte", models.F("snapshot_at")),
                ),
                name="morningopportunity_times_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("all_gates_settled__isnull", False),
                        ("outcomes__isnull", False),
                        ("runs__isnull", False),
                        ("sealed_at__isnull", False),
                        ("snapshot_at__isnull", False),
                        ("started_at__isnull", False),
                        ("status", "sealed"),
                        ("weather_ids__isnull", False),
                        models.Q(
                            models.Q(("attempts__gte", 1), ("paid_budget_spent", True)),
                            models.Q(("attempts", 0), ("paid_budget_spent", False)),
                            _connector="OR",
                        ),
                    ),
                    models.Q(
                        ("all_gates_settled__isnull", True),
                        ("blocked_until__isnull", True),
                        ("key_refused", False),
                        ("outcomes__isnull", True),
                        ("runs__isnull", True),
                        ("sealed_at__isnull", True),
                        ("snapshot_at__isnull", True),
                        ("weather_ids__isnull", True),
                        models.Q(
                            models.Q(
                                ("attempts__gte", 1),
                                ("paid_budget_spent", True),
                                ("started_at__isnull", False),
                                ("status", "running"),
                            ),
                            models.Q(
                                ("attempts", 0),
                                ("paid_budget_spent", False),
                                ("started_at__isnull", True),
                                ("status__in", ["pending", "superseded"]),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="morningopportunity_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="morningopportunity",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "sealed"), _negated=True),
                    models.Q(
                        django.db.models.lookups.Exact(
                            pyracast.db.JsonType("weather_ids"), "array"
                        ),
                        models.Q(
                            pyracast.db.JsonPathExists(
                                "weather_ids", models.Value('$[*] ? (@.type() != "number")')
                            ),
                            _negated=True,
                        ),
                        django.db.models.lookups.Exact(pyracast.db.JsonType("runs"), "array"),
                        models.Q(
                            pyracast.db.JsonPathExists(
                                "runs", models.Value('$[*] ? (@.type() != "object")')
                            ),
                            _negated=True,
                        ),
                        django.db.models.lookups.Exact(pyracast.db.JsonType("outcomes"), "object"),
                    ),
                    _connector="OR",
                ),
                name="morningopportunity_json_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="satellitelightday",
            index=models.Index(fields=["utc_date"], name="satellitelightday_date_idx"),
        ),
        migrations.AddConstraint(
            model_name="satellitelightday",
            constraint=models.UniqueConstraint(
                fields=("latitude", "longitude", "utc_date"),
                name="satellitelightday_point_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="satellitelightday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                ),
                name="satellitelightday_point_chk",
            ),
        ),
        migrations.CreateModel(
            name="WeatherAcquisitionConflict",
            fields=[
                (
                    "attempt",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.DO_NOTHING,
                        primary_key=True,
                        related_name="conflict",
                        serialize=False,
                        to="hosted_weather.weatherpurchaseattempt",
                    ),
                ),
                (
                    "conflict_kind",
                    models.CharField(
                        choices=[
                            ("unordered_named_conflict", "Unordered Named Conflict"),
                            ("fixed_slot_conflict", "Fixed Slot Conflict"),
                        ],
                        max_length=24,
                    ),
                ),
                ("hour_count", models.PositiveSmallIntegerField()),
                ("cell_latitude", models.FloatField()),
                ("cell_longitude", models.FloatField()),
                ("elevation_m", models.FloatField()),
                (
                    "ghi",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True)
                    ),
                ),
                (
                    "dni",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True)
                    ),
                ),
                (
                    "dhi",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True)
                    ),
                ),
                (
                    "temperature_2m",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True)
                    ),
                ),
                (
                    "wind_speed_10m",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.FloatField(null=True)
                    ),
                ),
                ("request", models.JSONField()),
                ("contract_sha256", models.CharField(max_length=64)),
                ("domain_evidence", models.JSONField()),
                ("sha256", models.CharField(max_length=64)),
                ("provenance_sha256", models.CharField(max_length=64)),
                ("fetched_at", models.DateTimeField()),
                ("received_at", models.DateTimeField()),
            ],
        ),
        migrations.AddField(
            model_name="weatherpurchaseattempt",
            name="item",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="attempts",
                to="hosted_weather.hostedrunrecheck",
            ),
        ),
        migrations.AddField(
            model_name="weatherpurchaseattempt",
            name="stored_run",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="acquisition_attempts",
                to="hosted_weather.hostedrun",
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
                    ("mode__in", ("paid", "free")),
                    (
                        "model__in",
                        ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"),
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
        migrations.CreateModel(
            name="WeatherGridDisposition",
            fields=[
                (
                    "change",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="disposition",
                        serialize=False,
                        to="hosted_weather.weathergridchange",
                    ),
                ),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("provider_grid_update", "Provider grid or elevation update reviewed"),
                            ("history_checked", "Series history checked; continuing"),
                            ("cause_unknown", "Cause unknown; reviewed"),
                        ],
                        max_length=32,
                    ),
                ),
                ("reviewed_at", models.DateTimeField()),
            ],
        ),
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(("key", 1)), name="weatherhistorysettings_key_chk"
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
        migrations.AddConstraint(
            model_name="weatherhistorysettings",
            constraint=models.CheckConstraint(
                condition=models.Q(("calls_per_month__range", (1, 1000000))),
                name="weatherhistorysettings_month_calls_chk",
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
        migrations.AddIndex(
            model_name="weatherpointspend",
            index=models.Index(
                fields=["mode", "extension_status", "extension_next_work_at"],
                name="weatherpointspend_ext_idx",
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
        migrations.AddField(
            model_name="weatherreceipt",
            name="attempt",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                to="hosted_weather.weatherpurchaseattempt",
            ),
        ),
        migrations.AddField(
            model_name="weatherreceipt",
            name="period",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="hosted_weather.weatherperiod",
            ),
        ),
        migrations.AddField(
            model_name="weatherincident",
            name="trigger_receipt",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="hosted_weather.weatherreceipt",
            ),
        ),
        migrations.AddField(
            model_name="weatherreceipt",
            name="service",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherservice"
            ),
        ),
        migrations.AddField(
            model_name="weatherperiod",
            name="service",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherservice"
            ),
        ),
        migrations.AddField(
            model_name="weatherincident",
            name="service",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherservice"
            ),
        ),
        migrations.AddField(
            model_name="weatherterms",
            name="service",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherservice"
            ),
        ),
        migrations.AddField(
            model_name="weatherservice",
            name="active_terms",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="hosted_weather.weatherterms",
            ),
        ),
        migrations.AddField(
            model_name="weatherreceipt",
            name="terms",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherterms"
            ),
        ),
        migrations.AddField(
            model_name="weatherusage",
            name="service",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.weatherservice"
            ),
        ),
        migrations.AddField(
            model_name="weathergridchange",
            name="after",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="grid_changes_after",
                to="hosted_weather.hostedrunevidence",
            ),
        ),
        migrations.AddField(
            model_name="weathergridchange",
            name="before",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="grid_changes_before",
                to="hosted_weather.hostedrunevidence",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunevidence_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("provenance_sha256__regex", "^[0-9a-f]{64}$")),
                name="hostedrunevidence_provenance_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_version__gte", 1)),
                name="hostedrunevidence_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("legacy", True), ("received_at__isnull", True)),
                    models.Q(("legacy", False), ("received_at__isnull", False)),
                    _connector="OR",
                ),
                name="hostedrunevidence_receipt_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast("contract", models.TextField()),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="hostedrunevidence_contract_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast(
                            "domain_evidence", models.TextField()
                        ),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="hostedrunevidence_domain_evidence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("ghi_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_ghi_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("dni_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_dni_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("dhi_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_dhi_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("temperature_2m_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_temperature_2m_mask_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("wind_speed_10m_mask__regex", "^([0-9a-f]{6}|[0-9a-f]{18})$")),
                name="hostedrunevidence_wind_speed_10m_mask_chk",
            ),
        ),
        migrations.AddField(
            model_name="hostedrunwithdrawal",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="hosted_run_withdrawals",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("conflict_kind__in", ["unordered_named_conflict", "fixed_slot_conflict"])
                ),
                name="weatheracquisitionconflict_conflict_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("conflict_kind", "fixed_slot_conflict"), ("hour_count", 24)),
                    models.Q(("conflict_kind", "unordered_named_conflict"), ("hour_count", 72)),
                    _connector="OR",
                ),
                name="weatheracquisitionconflict_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "ghi", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "ghi", function="array_ndims", output_field=models.IntegerField()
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
                name="weatheracquisitionconflict_ghi_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dni", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dni", function="array_ndims", output_field=models.IntegerField()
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
                name="weatheracquisitionconflict_dni_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dhi", function="cardinality", output_field=models.IntegerField()
                        ),
                        models.F("hour_count"),
                    ),
                    django.db.models.lookups.Exact(
                        models.Func(
                            "dhi", function="array_ndims", output_field=models.IntegerField()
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
                name="weatheracquisitionconflict_dhi_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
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
                name="weatheracquisitionconflict_temperature_2m_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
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
                name="weatheracquisitionconflict_wind_speed_10m_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(("contract_sha256__regex", "^[0-9a-f]{64}$")),
                name="weatheracquisitionconflict_contract_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(("sha256__regex", "^[0-9a-f]{64}$")),
                name="weatheracquisitionconflict_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(("provenance_sha256__regex", "^[0-9a-f]{64}$")),
                name="weatheracquisitionconflict_provenance_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast("request", models.TextField()),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="weatheracquisitionconflict_request_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionconflict",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.IContains(
                        django.db.models.functions.comparison.Cast(
                            "domain_evidence", models.TextField()
                        ),
                        "apikey",
                    ),
                    _negated=True,
                ),
                name="weatheracquisitionconflict_domain_evidence_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherpurchaseattempt",
            index=models.Index(
                condition=models.Q(("status__in", ("reserved", "armed"))),
                fields=["claim_expires_at", "id"],
                name="weatherpurchaseattempt_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("reserved", "armed"))),
                fields=("item",),
                name="weatherpurchaseattempt_one_active_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.UniqueConstraint(
                fields=("item", "generation"), name="weatherpurchaseattempt_item_gen_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("buyer__in", ["history", "morning"])),
                name="weatherpurchaseattempt_buyer_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("purpose__in", ["initial", "repair", "recheck", "fallback"])),
                name="weatherpurchaseattempt_purpose_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "reserved",
                            "armed",
                            "expired_in_flight",
                            "settled",
                            "cancelled_unsent",
                            "abandoned_unsent",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "stored_usable",
                            "stored_unusable",
                            "reused_equal",
                            "slot_blocked",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "explicit_empty",
                            "verified_absence",
                            "unsupported_request",
                            "malformed_response",
                            "access_refused",
                            "authentication_failed",
                            "quota_exceeded",
                            "unknown_denial",
                            "rate_limited",
                            "transient_failure",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "quality_decision__in",
                        [
                            "",
                            "withdrawn_repeat",
                            "admitted",
                            "reused_equal",
                            "strict_coverage_gain",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "slot_blocked",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_quality_decision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "refusal_reason_class__in",
                        [
                            "",
                            "non_400_refusal",
                            "missing_error_payload",
                            "endpoint_unverified",
                            "literal_mismatch",
                            "domain_mismatch",
                            "run_mismatch",
                        ],
                    )
                ),
                name="weatherpurchaseattempt_refusal_reason_class_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("outcome", "unsupported_request"),
                        models.Q(("refusal_reason_class", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("outcome", "unsupported_request"), _negated=True),
                        ("refusal_reason_class", ""),
                    ),
                    _connector="OR",
                ),
                name="weatherpurchaseattempt_refusal_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("generation__gte", 1), ("target_version__gte", 1)),
                name="weatherpurchaseattempt_generation_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("buyer", "morning"),
                        ("debit_month__isnull", True),
                        ("slot_at__isnull", False),
                    ),
                    models.Q(
                        ("buyer", "history"),
                        ("debit_month__day", 1),
                        ("debit_month__isnull", False),
                        ("slot_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="weatherpurchaseattempt_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("armed_at__isnull", True),
                        ("status__in", ("reserved", "cancelled_unsent", "abandoned_unsent")),
                    ),
                    models.Q(
                        ("armed_at__isnull", False),
                        ("status__in", ("armed", "expired_in_flight", "settled")),
                    ),
                    _connector="OR",
                ),
                name="weatherpurchaseattempt_armed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("outcome", ""),
                        ("settled_at__isnull", True),
                        ("status__in", ("reserved", "armed", "expired_in_flight")),
                    ),
                    models.Q(
                        ("outcome", ""),
                        ("settled_at__isnull", False),
                        ("status__in", ("cancelled_unsent", "abandoned_unsent")),
                    ),
                    models.Q(
                        ("settled_at__isnull", False),
                        ("status", "settled"),
                        models.Q(("outcome", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherpurchaseattempt_settlement_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("charge_refunded_at__isnull", False),
                        ("debit_month__isnull", False),
                        ("status__in", ("cancelled_unsent", "abandoned_unsent")),
                    ),
                    models.Q(
                        models.Q(
                            ("debit_month__isnull", False),
                            ("status__in", ("cancelled_unsent", "abandoned_unsent")),
                            _negated=True,
                        ),
                        ("charge_refunded_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="weatherpurchaseattempt_refund_chk",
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
                        ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global"),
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
        migrations.AddField(
            model_name="weathergriddisposition",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="weather_grid_dispositions",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(("ends_at__gt", models.F("starts_at"))),
                name="weatherperiod_dates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherperiod",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                expressions=[
                    ("service", "="),
                    (
                        models.Func(
                            "starts_at",
                            "ends_at",
                            function="tstzrange",
                            output_field=django.contrib.postgres.fields.ranges.DateTimeRangeField(),
                        ),
                        "&&",
                    ),
                ],
                name="weatherperiod_span_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ambiguous_weight__gte", 0),
                    ("non_ops_reported_weight__gte", 0),
                    ("non_ops_weight__gte", 0),
                    ("opening_lag_buffer__gte", 0),
                    ("opening_weight__gte", 0),
                    ("ops_reported_weight__gte", 0),
                    ("ops_weight__gte", 0),
                ),
                name="weatherperiod_weights_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "quota_exceeded",
                            "authentication_failed",
                            "unknown_denial",
                            "pricing_underestimated",
                            "endpoint_refused",
                            "contract_refused",
                            "point_model_refused",
                        ],
                    )
                ),
                name="weatherincident_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherincident",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "open")),
                fields=("service", "kind", "scope_key"),
                name="weatherincident_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherincident",
            constraint=models.UniqueConstraint(
                fields=("service", "generation"), name="weatherincident_service_gen_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("resolved_at__isnull", True), ("status", "open")),
                    models.Q(
                        ("resolution_evidence_at__isnull", False),
                        ("resolved_at__isnull", False),
                        ("status", "resolved"),
                        models.Q(("resolution_reference", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="weatherincident_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("site_scoped_origin", False),
                        models.Q(("endpoint", "satellite"), _negated=True),
                    ),
                    models.Q(
                        ("contract_sha256", ""),
                        ("model", ""),
                        ("point_latitude__isnull", True),
                        ("point_longitude__isnull", True),
                        ("trigger_receipt__isnull", True),
                        django.db.models.lookups.Exact(
                            django.db.models.functions.math.Mod(
                                models.Func(
                                    "opened_at",
                                    output_field=models.DecimalField(
                                        decimal_places=6, max_digits=24
                                    ),
                                    template="EXTRACT(EPOCH FROM %(expressions)s)",
                                ),
                                86400,
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
                            ),
                            0,
                        ),
                        django.db.models.lookups.Exact(
                            django.db.models.functions.math.Mod(
                                models.Func(
                                    "last_observed_at",
                                    output_field=models.DecimalField(
                                        decimal_places=6, max_digits=24
                                    ),
                                    template="EXTRACT(EPOCH FROM %(expressions)s)",
                                ),
                                86400,
                                output_field=models.DecimalField(decimal_places=6, max_digits=24),
                            ),
                            0,
                        ),
                    ),
                    _connector="OR",
                ),
                name="weatherincident_site_scoped_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherterms",
            constraint=models.UniqueConstraint(
                fields=("service", "version"), name="weatherterms_version_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherterms",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "reset_kind__in",
                        ["unverified", "subscription_day", "utc_month", "rolling_free"],
                    )
                ),
                name="weatherterms_reset_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherterms",
            constraint=models.CheckConstraint(
                condition=models.Q(("monthly_allowance__gte", 0)), name="weatherterms_weights_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherterms",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("max_pending_queue__gte", 1),
                    ("max_processing_slots__gte", 1),
                    ("operations_reserve_fraction", Decimal("0.2")),
                    ("reset_day__range", (1, 31)),
                    ("reset_hour_utc__lte", 23),
                ),
                name="weatherterms_limits_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherservice",
            constraint=models.CheckConstraint(
                condition=models.Q(("unverified_opening_weight__gte", 0)),
                name="weatherservice_weights_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherservice",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("credential_generation__gte", 1),
                    ("mode__in", ["paid", "dwd", "store", "free"]),
                ),
                name="weatherservice_mode_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherreceipt",
            index=models.Index(
                condition=models.Q(("status__in", ("reserved", "armed"))),
                fields=["expires_at", "id"],
                name="weatherreceipt_due_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="weatherreceipt",
            index=models.Index(
                condition=models.Q(("billed_weight__gt", 0)),
                fields=["service", "armed_at"],
                name="weatherreceipt_free_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "usage_class__in",
                        [
                            "history_entry",
                            "history_repair",
                            "history_forward",
                            "morning",
                            "satellite",
                            "satellite_backfill",
                            "diagnostic",
                        ],
                    )
                ),
                name="weatherreceipt_usage_class_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "reserved",
                            "armed",
                            "expired_in_flight",
                            "settled",
                            "cancelled_unsent",
                            "abandoned_unsent",
                        ],
                    )
                ),
                name="weatherreceipt_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("charge_bucket__in", ["", "entry", "forward", "repair"])),
                name="weatherreceipt_charge_bucket_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("billed_weight__gte", 0),
                    ("estimated_weight__gte", 0),
                    ("reported_weight__gte", 0),
                ),
                name="weatherreceipt_weights_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("site_scoped", False),
                        models.Q(
                            ("usage_class__in", ("satellite", "satellite_backfill")), _negated=True
                        ),
                        models.Q(("endpoint", "satellite"), _negated=True),
                    ),
                    models.Q(
                        ("attempt__isnull", True),
                        ("charge_bucket", ""),
                        ("debit_month__isnull", True),
                        ("endpoint", "satellite"),
                        ("exchange_kind", "satellite"),
                        ("point_latitude__isnull", True),
                        ("point_longitude__isnull", True),
                        ("point_mode", ""),
                        ("site_scoped", True),
                        models.Q(
                            models.Q(("purpose", "outage_scan"), ("usage_class", "satellite")),
                            models.Q(
                                ("purpose", "outage_backfill"),
                                ("usage_class", "satellite_backfill"),
                            ),
                            _connector="OR",
                        ),
                        models.Q(
                            ("status__in", ("reserved", "armed")),
                            models.Q(
                                ("armed_at__isnull", True),
                                ("expires_at__isnull", True),
                                ("processing_released_at__isnull", True),
                                ("refunded_at__isnull", True),
                                ("reserved_at__isnull", True),
                                ("settled_at__isnull", True),
                                ("weight_reconciled_at__isnull", True),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="weatherreceipt_site_scoped_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("expires_at__isnull", False),
                        ("processing_released", False),
                        ("reserved_at__isnull", False),
                        ("status__in", ("reserved", "armed")),
                        models.Q(
                            models.Q(
                                ("armed_at__isnull", True),
                                ("possible_transmission", False),
                                ("status", "reserved"),
                            ),
                            models.Q(
                                ("armed_at__isnull", False),
                                ("possible_transmission", True),
                                ("status", "armed"),
                            ),
                            _connector="OR",
                        ),
                    ),
                    models.Q(
                        models.Q(("status__in", ("reserved", "armed")), _negated=True),
                        ("processing_released", True),
                    ),
                    _connector="OR",
                ),
                name="weatherreceipt_processing_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("billed_weight", 0),
                        ("charge_refunded", True),
                        ("possible_transmission", False),
                        ("status__in", ("cancelled_unsent", "abandoned_unsent")),
                    ),
                    models.Q(
                        models.Q(
                            ("status__in", ("cancelled_unsent", "abandoned_unsent")), _negated=True
                        ),
                        ("billed_weight__gte", models.F("estimated_weight")),
                        ("charge_refunded", False),
                    ),
                    _connector="OR",
                ),
                name="weatherreceipt_refund_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherusage",
            constraint=models.UniqueConstraint(
                fields=("service", "utc_date", "usage_class"), name="weatherusage_day_class_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherusage",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ambiguous_weight__gte", 0),
                    ("billed_weight__gte", 0),
                    ("reported_weight__gte", 0),
                ),
                name="weatherusage_weights_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherusage",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "usage_class__in",
                        [
                            "history_entry",
                            "history_repair",
                            "history_forward",
                            "morning",
                            "satellite",
                            "satellite_backfill",
                            "diagnostic",
                        ],
                    )
                ),
                name="weatherusage_usage_class_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weathergridchange",
            index=models.Index(fields=["-detected_at", "-id"], name="weathergridchange_det_idx"),
        ),
        migrations.AddConstraint(
            model_name="weathergridchange",
            constraint=models.UniqueConstraint(
                fields=("before", "after"), name="weathergridchange_pair_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weathergridchange",
            constraint=models.CheckConstraint(
                condition=models.Q(("before", models.F("after")), _negated=True),
                name="weathergridchange_distinct_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "replacement_state__in",
                        [
                            "repair_queued",
                            "covered_by_other_version",
                            "explicit_gap_fixed_lead",
                            "explicit_gap_archive_boundary",
                            "explicit_gap_no_feed",
                        ],
                    )
                ),
                name="hostedrunwithdrawal_replacement_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="hostedrunwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__regex", "^\\s*$"), _negated=True),
                name="hostedrunwithdrawal_reason_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weathergriddisposition",
            index=models.Index(fields=["reviewed_at"], name="weathergriddisposition_at_idx"),
        ),
        migrations.AddConstraint(
            model_name="weathergriddisposition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("reason__in", ["provider_grid_update", "history_checked", "cause_unknown"])
                ),
                name="weathergriddisposition_reason_chk",
            ),
        ),
        migrations.RunPython(seed_settings),
        migrations.RunPython(seed_archive_floors),
        migrations.RunPython(open_roads),
        migrations.RunSQL(
            [
                """
CREATE FUNCTION refuse_hostedrunwithdrawal_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Weather withdrawals are immutable' USING ERRCODE = '23514';
        END;
        $$
""",
                """
CREATE TRIGGER hostedrunwithdrawal_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_hostedrunwithdrawal
    FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunwithdrawal_change()
""",
                """
CREATE FUNCTION guard_withdrawal_time() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM hosted_weather_hostedrunavailability
                WHERE run_id = NEW.run_id AND available_at > NEW.withdrawn_at
            ) THEN
                RAISE EXCEPTION 'Withdrawal predates availability' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER hostedrunwithdrawal_time_guard
    BEFORE INSERT ON hosted_weather_hostedrunwithdrawal
    FOR EACH ROW EXECUTE FUNCTION guard_withdrawal_time()
""",
                """
CREATE FUNCTION refuse_hostedrun_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Stored hosted runs are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER hostedrun_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_hostedrun
    FOR EACH ROW EXECUTE FUNCTION refuse_hostedrun_change()
""",
                """
CREATE FUNCTION refuse_hostedrunevidence_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Stored weather evidence and availability are immutable'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER hostedrunevidence_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_hostedrunevidence
    FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunevidence_change()
""",
                """
CREATE FUNCTION refuse_hostedrunavailability_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Stored weather evidence and availability are immutable'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER hostedrunavailability_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_hostedrunavailability
    FOR EACH ROW EXECUTE FUNCTION refuse_hostedrunavailability_change()
""",
                """
CREATE FUNCTION refuse_weather_conflict_change() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Weather conflicts are immutable' USING ERRCODE = '23514';
        END;
        $$
""",
                """
CREATE TRIGGER weatheracquisitionconflict_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_weatheracquisitionconflict
    FOR EACH ROW EXECUTE FUNCTION refuse_weather_conflict_change()
""",
                """
CREATE FUNCTION guard_weather_acquisition() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR
                (OLD.status, NEW.status) NOT IN (
                    ('reserved','armed'), ('reserved','cancelled_unsent'),
                    ('reserved','abandoned_unsent'), ('armed','settled'),
                    ('armed','expired_in_flight'), ('expired_in_flight','settled')
                ) OR
                (OLD.id, OLD.token, OLD.item_id, OLD.generation, OLD.target_version,
                 OLD.buyer, OLD.purpose, OLD.opportunity_at, OLD.slot_at, OLD.reserved_at,
                 OLD.debit_month)
                IS DISTINCT FROM
                (NEW.id, NEW.token, NEW.item_id, NEW.generation, NEW.target_version,
                 NEW.buyer, NEW.purpose, NEW.opportunity_at, NEW.slot_at, NEW.reserved_at,
                 NEW.debit_month)
                OR (OLD.armed_at IS NOT NULL AND
                    (OLD.armed_at IS DISTINCT FROM NEW.armed_at OR
                     OLD.claim_expires_at IS DISTINCT FROM NEW.claim_expires_at OR
                     NEW.charge_refunded_at IS NOT NULL))
                OR (OLD.expired_at IS NOT NULL AND OLD.expired_at IS DISTINCT FROM NEW.expired_at)
            THEN
                RAISE EXCEPTION 'Invalid weather attempt transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER weatherpurchaseattempt_lifecycle
    BEFORE DELETE OR UPDATE ON hosted_weather_weatherpurchaseattempt
    FOR EACH ROW EXECUTE FUNCTION guard_weather_acquisition()
""",
                """
CREATE FUNCTION refuse_weathergridchange_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Weather grid changes and dispositions are immutable'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER weathergridchange_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_weathergridchange
    FOR EACH ROW EXECUTE FUNCTION refuse_weathergridchange_change()
""",
                """
CREATE FUNCTION refuse_weathergriddisposition_change() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Weather grid changes and dispositions are immutable'
                    USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER weathergriddisposition_immutable
    BEFORE DELETE OR UPDATE ON hosted_weather_weathergriddisposition
    FOR EACH ROW EXECUTE FUNCTION refuse_weathergriddisposition_change()
""",
                """
CREATE FUNCTION guard_weathergridchange_insert() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM hosted_weather_hostedrunevidence ea
                JOIN hosted_weather_hostedrun a ON a.id = ea.run_id
                JOIN hosted_weather_hostedrunevidence eb
                  ON (ea.contract_version, ea.contract_sha256) =
                     (eb.contract_version, eb.contract_sha256)
                JOIN hosted_weather_hostedrun b ON b.id = eb.run_id
                WHERE ea.run_id = NEW.before_id AND eb.run_id = NEW.after_id
                  AND (a.latitude, a.longitude, a.mode, a.model, a.kind) =
                      (b.latitude, b.longitude, b.mode, b.model, b.kind)
                  AND EXTRACT(HOUR FROM a.first_hour AT TIME ZONE 'UTC') =
                      EXTRACT(HOUR FROM b.first_hour AT TIME ZONE 'UTC')
                  AND (a.first_hour, a.version) < (b.first_hour, b.version)
                  AND a.cell_latitude BETWEEN -90 AND 90 AND b.cell_latitude BETWEEN -90 AND 90
                  AND a.cell_longitude BETWEEN -180 AND 180
                  AND b.cell_longitude BETWEEN -180 AND 180
                  AND a.elevation_m >= -12000 AND a.elevation_m < 44331
                  AND b.elevation_m >= -12000 AND b.elevation_m < 44331
                  AND (a.cell_latitude, a.cell_longitude, a.elevation_m) <>
                      (b.cell_latitude, b.cell_longitude, b.elevation_m)
            ) THEN
                RAISE EXCEPTION 'Invalid weather grid comparison' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER weathergridchange_insert_guard
    BEFORE INSERT ON hosted_weather_weathergridchange
    FOR EACH ROW EXECUTE FUNCTION guard_weathergridchange_insert()
""",
                """
CREATE FUNCTION guard_weatherterms() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Weather terms are immutable' USING ERRCODE = '23514';
        END;
        $$
""",
                """
CREATE TRIGGER weatherterms_lifecycle
    BEFORE DELETE OR UPDATE ON hosted_weather_weatherterms
    FOR EACH ROW EXECUTE FUNCTION guard_weatherterms()
""",
                """
CREATE FUNCTION guard_weatherreceipt() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR (OLD.status,NEW.status) NOT IN (
                    ('reserved','armed'),('reserved','abandoned_unsent'),
                    ('reserved','cancelled_unsent'),('armed','settled'),
                    ('armed','expired_in_flight'),('expired_in_flight','settled')
                ) OR OLD.processing_released AND NOT NEW.processing_released
                OR OLD.charge_refunded AND NOT NEW.charge_refunded
                OR OLD.weight_reconciled AND NOT NEW.weight_reconciled
                OR OLD.possible_transmission AND NOT NEW.possible_transmission
                OR (OLD.id,OLD.token,OLD.service_id,OLD.credential_generation,OLD.attempt_id,
                    OLD.terms_id,OLD.period_id,OLD.utc_date,OLD.usage_class,OLD.estimated_weight,
                    OLD.endpoint,OLD.exchange_kind,OLD.purpose,OLD.site_scoped,OLD.point_latitude,
                    OLD.point_longitude,OLD.point_mode,OLD.charge_bucket,OLD.debit_month)
                IS DISTINCT FROM
                   (NEW.id,NEW.token,NEW.service_id,NEW.credential_generation,NEW.attempt_id,
                    NEW.terms_id,NEW.period_id,NEW.utc_date,NEW.usage_class,NEW.estimated_weight,
                    NEW.endpoint,NEW.exchange_kind,NEW.purpose,NEW.site_scoped,NEW.point_latitude,
                    NEW.point_longitude,NEW.point_mode,NEW.charge_bucket,NEW.debit_month)
            THEN
                RAISE EXCEPTION 'Invalid weatherreceipt transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER weatherreceipt_lifecycle
    BEFORE DELETE OR UPDATE ON hosted_weather_weatherreceipt
    FOR EACH ROW EXECUTE FUNCTION guard_weatherreceipt()
""",
                """
CREATE FUNCTION guard_weatherincident() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR OLD.status='resolved' OR NEW.last_observed_at < OLD.last_observed_at
                OR (OLD.id,OLD.service_id,OLD.generation,OLD.kind,OLD.scope,OLD.scope_key,
                    OLD.opened_at,OLD.site_scoped_origin,OLD.credential_generation,
                    OLD.trigger_receipt_id,OLD.endpoint,OLD.exchange_kind,OLD.contract_sha256,
                    OLD.point_latitude,OLD.point_longitude,OLD.model)
                IS DISTINCT FROM
                   (NEW.id,NEW.service_id,NEW.generation,NEW.kind,NEW.scope,NEW.scope_key,
                    NEW.opened_at,NEW.site_scoped_origin,NEW.credential_generation,
                    NEW.trigger_receipt_id,NEW.endpoint,NEW.exchange_kind,NEW.contract_sha256,
                    NEW.point_latitude,NEW.point_longitude,NEW.model)
            THEN
                RAISE EXCEPTION 'Invalid weatherincident transition' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",  # noqa: E501
                """
CREATE TRIGGER weatherincident_lifecycle
    BEFORE DELETE OR UPDATE ON hosted_weather_weatherincident
    FOR EACH ROW EXECUTE FUNCTION guard_weatherincident()
""",
                """
CREATE FUNCTION guard_morningopportunity_lifecycle() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.status IN ('sealed', 'superseded') AND
                    OLD.reference_at <= statement_timestamp() - INTERVAL '2 days' THEN
                    RETURN OLD;
                END IF;
            ELSIF (OLD.status, NEW.status) IN (
                ('pending','running'), ('pending','sealed'), ('pending','superseded'),
                ('running','running'), ('running','sealed')
            ) AND (OLD.id, OLD.latitude, OLD.longitude, OLD.mode, OLD.feed_contract_sha256,
                   OLD.timezone, OLD.reference_at, OLD.check_at, OLD.available_at, OLD.created_at)
                IS NOT DISTINCT FROM
                  (NEW.id, NEW.latitude, NEW.longitude, NEW.mode, NEW.feed_contract_sha256,
                   NEW.timezone, NEW.reference_at, NEW.check_at, NEW.available_at, NEW.created_at)
                AND (NOT OLD.paid_budget_spent OR NEW.paid_budget_spent)
                AND (OLD.started_at IS NULL OR OLD.started_at = NEW.started_at)
                AND (NEW.status <> 'sealed' OR OLD.paid_budget_spent = NEW.paid_budget_spent)
            THEN
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'Invalid morning opportunity transition' USING ERRCODE = '23514';
        END;
        $$
""",
                """
CREATE TRIGGER morningopportunity_lifecycle
    BEFORE DELETE OR UPDATE ON hosted_weather_morningopportunity
    FOR EACH ROW EXECUTE FUNCTION guard_morningopportunity_lifecycle()
""",
            ]
        ),
    ]
