from decimal import Decimal
from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
import django.db.models.functions.math
import django.db.models.lookups
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

import pyracast.openmeteo.access
from pyracast import schema_objects
from pyracast.db import stored_rows


def transfer(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = timezone.now()
    services = stored_rows(apps, schema_editor, "hosted_weather.WeatherService")
    terms = stored_rows(apps, schema_editor, "hosted_weather.WeatherTerms")
    for mode in ("paid", "free"):
        paid = mode == "paid"
        service = services.create(mode=mode, unverified_opening_weight=100000 if paid else None)
        service.active_terms = terms.create(
            service=service,
            version=1,
            verified=not paid,
            reset_kind="unverified" if paid else "rolling_free",
            monthly_allowance=5000000 if paid else None,
            max_processing_slots=2 if paid else 1,
            max_pending_queue=256 if paid else 5,
            free_per_minute=None if paid else 600,
            free_per_hour=None if paid else 5000,
            free_per_day=None if paid else 10000,
            weight_rules={"base_variables": 10, "base_hours": 336},
            recorded_at=now,
            effective_from=now,
        )
        service.save(using=schema_editor.connection.alias, update_fields=("active_terms",))


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("hosted_weather", "0013_weather_grid_changes"),
    ]

    operations: ClassVar[list[Operation]] = [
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
                        choices=[("paid", "paid"), ("free", "free")], max_length=4, unique=True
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
        migrations.RemoveConstraint(
            model_name="hostedrunrecheck",
            name="hostedrunrecheck_last_validated_outcome_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherpurchaseattempt",
            name="weatherpurchaseattempt_outcome_chk",
        ),
        migrations.AddField(
            model_name="weatherhistorysettings",
            name="monthly_guard_review",
            field=models.CharField(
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
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="last_validated_outcome",
            field=models.CharField(
                blank=True,
                choices=[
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
        migrations.AlterField(
            model_name="weatherpurchaseattempt",
            name="outcome",
            field=models.CharField(
                blank=True,
                choices=[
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
        migrations.AddConstraint(
            model_name="hostedrunrecheck",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_validated_outcome__in",
                        [
                            "",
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
            model_name="weatherpurchaseattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        [
                            "",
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
                    (
                        "mode__in",
                        [
                            pyracast.openmeteo.access.Mode["PAID"],
                            pyracast.openmeteo.access.Mode["FREE"],
                        ],
                    ),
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
                        models.Q(("usage_class", "satellite"), _negated=True),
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
                        ("purpose", "outage_scan"),
                        ("site_scoped", True),
                        ("usage_class", "satellite"),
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
                            "diagnostic",
                        ],
                    )
                ),
                name="weatherusage_usage_class_chk",
            ),
        ),
        migrations.RunPython(transfer),
        migrations.RemoveConstraint(
            model_name="weatherhistoryallowance",
            name="weatherhistoryallowance_month_chk",
        ),
        migrations.DeleteModel(
            name="WeatherHistoryAllowance",
        ),
        migrations.RemoveConstraint(
            model_name="weatherhistoryhold",
            name="weatherhistoryhold_key_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherhistoryhold",
            name="weatherhistoryhold_refusal_chk",
        ),
        migrations.DeleteModel(
            name="WeatherHistoryHold",
        ),
        migrations.RemoveConstraint(
            model_name="weatherlivefeedback",
            name="weatherlivefeedback_mode_slot_uniq",
        ),
        migrations.RemoveConstraint(
            model_name="weatherlivefeedback",
            name="weatherlivefeedback_mode_chk",
        ),
        migrations.DeleteModel(
            name="WeatherLiveFeedback",
        ),
        *schema_objects.operations("hosted_weather", "0014_weather_accounts"),
    ]
