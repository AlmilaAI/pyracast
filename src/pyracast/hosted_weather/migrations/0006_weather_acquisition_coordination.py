from datetime import datetime, timedelta
from typing import Any, ClassVar

import django.contrib.postgres.fields
import django.db.models.deletion
import django.db.models.functions.comparison
import django.db.models.functions.math
import django.db.models.lookups
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast import schema_objects
from pyracast.db import stored_rows
from pyracast.forecast_method.contract import Site
from pyracast.forecast_method.weather_selection import daylight_starts
from pyracast.hosted_weather.contracts import contract_sha256
from pyracast.hosted_weather.plan import run_published_at
from pyracast.openmeteo.series import HOUR, Model

DAY = timedelta(days=1)


def _usable(row: Any) -> bool:
    mask = (
        int(row.ghi_mask, 16)
        & int(row.dni_mask, 16)
        & int(row.dhi_mask, 16)
        & int(row.temperature_2m_mask, 16)
    )
    run = row.run
    if not mask or not (
        -90 <= run.cell_latitude <= 90
        and -180 <= run.cell_longitude <= 180
        and -12000 <= run.elevation_m < 44331
    ):
        return False
    site = Site(float(run.latitude), float(run.longitude), run.elevation_m)
    return bool(
        daylight_starts(
            site, tuple(run.first_hour + i * HOUR for i in range(run.hour_count) if mask & 1 << i)
        )
    )


def _matching(evidence: models.QuerySet[Any], item: Any) -> models.QuerySet[Any]:
    return evidence.select_related("run").filter(
        contract_sha256=item.contract_sha256,
        run__latitude=item.latitude,
        run__longitude=item.longitude,
        run__mode=item.mode,
        run__model=item.model,
        run__kind=item.kind,
        run__first_hour=item.first_hour,
    )


def _carry_markers(
    load: Any, items: models.QuerySet[Any], evidence: models.QuerySet[Any], now: datetime
) -> None:
    for key, marker in load.set_aside.items():
        model, kind, stamp = key.split("/")
        start = datetime.fromisoformat(stamp)
        due = now
        if kind == "single_run":
            if not marker.get("deferred_until"):
                continue
            due = min(
                datetime.fromisoformat(marker["deferred_until"]),
                run_published_at(Model(model), start) + DAY,
            )
            if due <= now:
                continue
        elif not marker.get("recheck_at"):
            continue
        fields = dict(
            latitude=load.latitude,
            longitude=load.longitude,
            mode=load.mode,
            model=model,
            kind=kind,
            first_hour=start,
            contract_sha256=contract_sha256(load.mode, model, kind),
        )
        existing = items.filter(**fields).first()
        item = existing or items.model(**fields)
        matches = _matching(evidence, item)
        if kind != "single_run":
            if existing or matches.exists():
                continue
            item.cause = "legacy_ambiguous_recheck"
        else:
            if item.cause == "mature_unusable_stored" or any(_usable(row) for row in matches):
                continue
            item.cause = "young_deferral"
            due = max(item.due_at or due, due)
        item.due_at = due
        item.recorded_at = item.recorded_at or load.created_at
        item.save(using=items.db)


def classify_history(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    items = stored_rows(apps, schema_editor, "hosted_weather.HostedRunRecheck")
    loads = stored_rows(apps, schema_editor, "hosted_weather.WeatherHistoryLoad")
    evidence = stored_rows(apps, schema_editor, "hosted_weather.HostedRunEvidence")
    now = timezone.now()
    for item in items.order_by("pk").iterator(chunk_size=500):
        matches = _matching(evidence, item).filter(run__fetched_at__gte=item.first_hour + DAY)
        if any(not _usable(row) for row in matches):
            item.cause = "mature_unusable_stored"
            item.due_at = item.recorded_at + 30 * DAY
            item.last_validated_outcome = "stored_unusable"
        else:
            item.cause = "legacy_ambiguous_recheck"
            item.due_at = now
        item.save(using=items.db)
    for load in loads.exclude(set_aside={}).order_by("pk").iterator(chunk_size=500):
        _carry_markers(load, items, evidence, now)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0005_hosted_weather_contracts_and_availability"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherAcquisitionAttempt",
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
            name="WeatherLiveFeedback",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "mode",
                    models.CharField(choices=[("paid", "paid"), ("free", "free")], max_length=4),
                ),
                ("slot_at", models.DateTimeField()),
                ("access_refused", models.BooleanField(default=False)),
                ("blocked_until", models.DateTimeField(null=True)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="hostedrunrecheck",
            name="hostedrunrecheck_kind_chk",
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="active_claim_expires_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="active_claim_token",
            field=models.UUIDField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="cause",
            field=models.CharField(
                blank=True,
                choices=[
                    ("mature_confirmed_absence", "Mature Confirmed Absence"),
                    ("mature_unusable_stored", "Mature Unusable Stored"),
                    ("young_deferral", "Young Deferral"),
                    ("legacy_ambiguous_recheck", "Legacy Ambiguous Recheck"),
                ],
                default="",
                max_length=28,
            ),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="due_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="last_attempted_version",
            field=models.PositiveSmallIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="last_confirmed_fetched_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="last_validated_generation",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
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
                    ("rate_limited", "Rate Limited"),
                    ("transient_failure", "Transient Failure"),
                ],
                default="",
                max_length=28,
            ),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="next_generation",
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="recovery_observed_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="hostedrunrecheck",
            name="retry_after_until",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="pending_attempt_prev_trial_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="pending_attempt_recheck",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="pending_attempt_token",
            field=models.UUIDField(null=True),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="pending_attempt_trial",
            field=models.BooleanField(default=False),
        ),
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="kind",
            field=models.CharField(
                choices=[
                    ("single_run", "single_run"),
                    ("fixed_24h", "fixed_24h"),
                    ("fixed_48h", "fixed_48h"),
                ],
                max_length=10,
            ),
        ),
        migrations.AlterField(
            model_name="hostedrunrecheck",
            name="recorded_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddIndex(
            model_name="hostedrunrecheck",
            index=models.Index(
                fields=["latitude", "longitude", "mode", "due_at"], name="weather_point_due_idx"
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
                condition=models.Q(("kind__in", ("single_run", "fixed_24h", "fixed_48h"))),
                name="hostedrunrecheck_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherhistoryload",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("pending_attempt_prev_trial_at__isnull", True),
                        ("pending_attempt_recheck", False),
                        ("pending_attempt_token__isnull", True),
                        ("pending_attempt_trial", False),
                    ),
                    models.Q(
                        ("pending_attempt_token__isnull", False),
                        ("status__in", ("queued", "loading", "limit", "stopped")),
                    ),
                    _connector="OR",
                ),
                name="weatherhistoryload_pending_attempt_chk",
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
                        to="hosted_weather.weatheracquisitionattempt",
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
            model_name="weatheracquisitionattempt",
            name="item",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="attempts",
                to="hosted_weather.hostedrunrecheck",
            ),
        ),
        migrations.AddField(
            model_name="weatheracquisitionattempt",
            name="stored_run",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.DO_NOTHING,
                related_name="acquisition_attempts",
                to="hosted_weather.hostedrun",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherlivefeedback",
            constraint=models.UniqueConstraint(
                fields=("mode", "slot_at"), name="weatherlivefeedback_mode_slot_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherlivefeedback",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])),
                name="weatherlivefeedback_mode_chk",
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
            model_name="weatheracquisitionattempt",
            index=models.Index(
                condition=models.Q(("status__in", ("reserved", "armed"))),
                fields=["claim_expires_at", "id"],
                name="weather_active_expiry_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("reserved", "armed"))),
                fields=("item",),
                name="weatheracquisitionattempt_one_active_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.UniqueConstraint(
                fields=("item", "generation"), name="weatheracquisitionattempt_item_gen_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("buyer__in", ["history", "morning"])),
                name="weatheracquisitionattempt_buyer_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("purpose__in", ["initial", "repair", "recheck", "fallback"])),
                name="weatheracquisitionattempt_purpose_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                            "rate_limited",
                            "transient_failure",
                        ],
                    )
                ),
                name="weatheracquisitionattempt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "quality_decision__in",
                        [
                            "",
                            "admitted",
                            "reused_equal",
                            "strict_coverage_gain",
                            "withheld_conflict",
                            "fixed_conflict_retained",
                            "slot_blocked",
                        ],
                    )
                ),
                name="weatheracquisitionattempt_quality_decision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_refusal_reason_class_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_refusal_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
            constraint=models.CheckConstraint(
                condition=models.Q(("generation__gte", 1), ("target_version__gte", 1)),
                name="weatheracquisitionattempt_generation_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_armed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_settlement_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatheracquisitionattempt",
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
                name="weatheracquisitionattempt_refund_chk",
            ),
        ),
        migrations.RunPython(classify_history, migrations.RunPython.noop),
        migrations.RemoveField(
            model_name="weatherhistoryload",
            name="set_aside",
        ),
        *schema_objects.operations("hosted_weather", "0006_weather_acquisition_coordination"),
    ]
