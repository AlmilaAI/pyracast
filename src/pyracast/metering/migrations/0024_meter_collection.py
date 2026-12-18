import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps

from pyracast import schema_objects


def _dedupe_slots_for_rollback(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    jobs = apps.get_model("metering", "EpiasCollectionJob")
    snapshots = apps.get_model("metering", "EpiasSnapshot")
    referenced = set(snapshots.objects.values_list("job_id", flat=True))
    rows = list(
        jobs.objects.values_list(
            "id",
            "connection_id",
            "connection_revision",
            "configuration_id",
            "source_kind",
            "target_date",
            "scheduled_for",
        )
    )
    rows.sort(key=lambda row: (row[0] in referenced, row[0]), reverse=True)
    seen: set[tuple[object, ...]] = set()
    removable: list[int] = []
    for row_id, *slot in rows:
        key = tuple(slot)
        if key in seen:
            removable.append(row_id)
        else:
            seen.add(key)
    jobs.objects.filter(pk__in=removable).delete()
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


class Migration(migrations.Migration):
    dependencies = (
        ("metering", "0023_shared_market_directory"),
        ("plants", "0034_production_import_job"),
    )

    operations = (
        migrations.CreateModel(
            name="MeterTransmission",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("token", models.UUIDField()),
                ("generation", models.PositiveIntegerField()),
                ("page_number", models.PositiveSmallIntegerField(default=1)),
                (
                    "call_kind",
                    models.CharField(
                        choices=[("data_page", "Page"), ("sign_in", "Sign In")],
                        default="data_page",
                        max_length=12,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("reserved", "Reserved"),
                            ("armed", "Armed"),
                            ("settled", "Settled"),
                            ("expired_in_flight", "Expired"),
                            ("cancelled_unsent", "Cancelled"),
                            ("abandoned_unsent", "Abandoned"),
                        ],
                        default="reserved",
                        max_length=24,
                    ),
                ),
                ("reserved_at", models.DateTimeField()),
                ("armed_at", models.DateTimeField(null=True)),
                ("claim_expires_at", models.DateTimeField(null=True)),
                ("settled_at", models.DateTimeField(null=True)),
                ("expired_at", models.DateTimeField(null=True)),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                (
                    "outcome_code",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("ok_complete", "Complete"),
                            ("ok_partial", "Partial"),
                            ("ok_empty", "Empty"),
                            ("page_received", "Page"),
                            ("signed_in", "Signed In"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_missing", "Missing"),
                            ("credentials_rejected", "Rejected"),
                            ("retry_window_expired", "Deadline"),
                            ("timeout", "Timeout"),
                            ("network", "Network"),
                            ("slow_body", "Slow Body"),
                            ("http_5xx", "Server"),
                            ("http_4xx", "Client"),
                            ("invalid_pagination", "Pagination"),
                            ("response_changed", "Changed"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                        ],
                        max_length=32,
                    ),
                ),
                (
                    "stored_receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterCollection",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("provider", models.CharField(default="epias", max_length=32)),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("timezone_name", models.CharField(default="Europe/Istanbul", max_length=64)),
                ("eic", models.CharField(max_length=100)),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("public_scope_key", models.CharField(blank=True, max_length=64)),
                (
                    "contract_version",
                    models.CharField(default="hour-start-istanbul-v1", max_length=40),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("active", "Active"),
                            ("stopped", "Stopped"),
                            ("blocked_directory", "Blocked Directory"),
                        ],
                        default="active",
                        max_length=24,
                    ),
                ),
                ("block_reason", models.CharField(blank=True, max_length=32)),
                ("state_version", models.PositiveIntegerField(default=1)),
                ("opened_at", models.DateTimeField()),
                ("stopped_at", models.DateTimeField(null=True)),
                ("stopped_reason", models.CharField(blank=True, max_length=500)),
                ("last_served_at", models.DateTimeField(null=True)),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=["status", "last_served_at", "id"], name="metercollection_active_idx"
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            ("source_kind__in", ["realtime_generation", "settlement_injection"])
                        ),
                        name="metercollection_source_kind_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ["active", "stopped", "blocked_directory"])
                        ),
                        name="metercollection_status_chk",
                    ),
                    models.UniqueConstraint(
                        fields=(
                            "provider",
                            "source_kind",
                            "timezone_name",
                            "eic",
                            "provider_plant_id",
                            "public_scope_key",
                            "contract_version",
                        ),
                        name="metercollection_identity_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("eic__regex", "^[A-Z0-9-]{16}$"),
                            ("provider", "epias"),
                            ("provider_plant_id__gte", 1),
                            ("timezone_name", "Europe/Istanbul"),
                            models.Q(("contract_version", ""), _negated=True),
                        ),
                        name="metercollection_identity_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("status", "stopped"),
                                ("stopped_at__isnull", False),
                                ("stopped_reason__regex", "\\S"),
                            ),
                            models.Q(
                                models.Q(("status", "stopped"), _negated=True),
                                ("stopped_at__isnull", True),
                                ("stopped_reason", ""),
                            ),
                            _connector="OR",
                        ),
                        name="metercollection_stopped_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                (
                                    "block_reason__in",
                                    [
                                        "directory_omitted",
                                        "directory_ambiguous",
                                        "directory_contradiction",
                                    ],
                                ),
                                ("status", "blocked_directory"),
                            ),
                            models.Q(
                                models.Q(("status", "blocked_directory"), _negated=True),
                                ("block_reason", ""),
                            ),
                            _connector="OR",
                        ),
                        name="metercollection_blocked_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MeterPeriod",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("period_start", models.DateField()),
                ("period_end", models.DateField()),
                (
                    "coverage_state",
                    models.CharField(
                        choices=[
                            ("unknown", "Unknown"),
                            ("complete", "Complete"),
                            ("partial", "Partial"),
                            ("empty", "Empty"),
                            ("withdrawn", "Withdrawn"),
                            ("unresolved_conflict", "Conflict"),
                        ],
                        default="unknown",
                        max_length=24,
                    ),
                ),
                ("missing_hours", models.PositiveSmallIntegerField(default=0)),
                ("latest_complete_at", models.DateTimeField(null=True)),
                ("latest_checked_at", models.DateTimeField(null=True)),
                ("repair_nights_used", models.PositiveSmallIntegerField(default=0)),
                ("last_repair_night", models.DateField(null=True)),
                ("repair_exhausted_at", models.DateTimeField(null=True)),
                ("next_generation", models.PositiveIntegerField(default=1)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "latest_receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterIncident",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("required_edition", models.CharField(blank=True, max_length=64)),
                (
                    "fault_kind",
                    models.CharField(
                        choices=[
                            ("response_changed", "Changed"),
                            ("invalid_pagination", "Pagination"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                            ("repair_exhausted", "Exhausted"),
                            ("directory_omitted", "Omitted"),
                            ("directory_ambiguous", "Ambiguous"),
                            ("directory_contradiction", "Contradiction"),
                            ("withdrawal_conflict", "Withdrawal"),
                        ],
                        max_length=32,
                    ),
                ),
                ("opened_at", models.DateTimeField()),
                ("resolved_at", models.DateTimeField(null=True)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "period",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.meterperiod",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MeterRequirement",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("check_key", models.CharField(max_length=64)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("initial", "Initial"),
                            ("reopen", "Reopen"),
                            ("nightly", "Nightly"),
                            ("repair", "Repair"),
                            ("publication_recheck", "Publication"),
                            ("withdrawal_recheck", "Withdrawal"),
                            ("incident_recheck", "Incident"),
                        ],
                        max_length=24,
                    ),
                ),
                ("background", models.BooleanField(default=False)),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("completed", "Complete"),
                            ("completed_partial", "Partial"),
                            ("completed_empty", "Empty"),
                            ("failed", "Failed"),
                            ("superseded", "Superseded"),
                        ],
                        default="pending",
                        max_length=24,
                    ),
                ),
                ("scheduled_for", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("retry_until", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("publication_checks", models.PositiveSmallIntegerField(default=0)),
                ("generation", models.PositiveIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("ok_complete", "Complete"),
                            ("ok_partial", "Partial"),
                            ("ok_empty", "Empty"),
                            ("page_received", "Page"),
                            ("signed_in", "Signed In"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_missing", "Missing"),
                            ("credentials_rejected", "Rejected"),
                            ("retry_window_expired", "Deadline"),
                            ("timeout", "Timeout"),
                            ("network", "Network"),
                            ("slow_body", "Slow Body"),
                            ("http_5xx", "Server"),
                            ("http_4xx", "Client"),
                            ("invalid_pagination", "Pagination"),
                            ("response_changed", "Changed"),
                            ("identity_mismatch", "Mismatch"),
                            ("response_too_large", "Too Large"),
                            ("unsafe_response", "Unsafe"),
                        ],
                        max_length=40,
                    ),
                ),
                (
                    "last_call",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("sign_in", "Sign-in"),
                            ("plant_list", "Plant list"),
                            ("units_by_plant", "Units by plant"),
                            ("units_by_org", "Units by organization"),
                            ("organization_list", "Organization list"),
                            ("unit_check", "Unit check"),
                            ("plan", "Plan"),
                            ("realtime_directory", "Realtime directory"),
                            ("settlement_directory", "Settlement directory"),
                            ("realtime_generation", "Realtime generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("attempt_ended_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "active_meter_request",
                    models.ForeignKey(
                        db_index=False,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterrequest",
                    ),
                ),
                (
                    "period",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.meterperiod"
                    ),
                ),
                (
                    "receipt",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.meterreceipt",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="requirement",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.meterrequirement",
            ),
        ),
        migrations.CreateModel(
            name="MeterSubscription",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("meter_period_start", models.PositiveIntegerField()),
                (
                    "source_kind",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("entry_market_day", models.DateField()),
                ("entry_floor_day", models.DateField()),
                ("entered_at", models.DateTimeField()),
                ("settlement_enriched_at", models.DateTimeField(null=True)),
                ("active", models.BooleanField(default=True)),
                (
                    "collection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.metercollection"
                    ),
                ),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="metering.epiasconnection"
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="subscription",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.metersubscription",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("subscription__isnull", False)),
                fields=("subscription", "connection_revision", "configuration", "requirement"),
                name="epiascollectionjob_projection_uniq",
            ),
        ),
        migrations.AddField(
            model_name="metertransmission",
            name="requirement",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.meterrequirement"
            ),
        ),
        migrations.AddField(
            model_name="meterincident",
            name="causal_transmission",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.metertransmission",
            ),
        ),
        migrations.AddField(
            model_name="meterincident",
            name="resolved_by_transmission",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.metertransmission",
            ),
        ),
        migrations.AddIndex(
            model_name="meterperiod",
            index=models.Index(
                fields=["collection", "coverage_state", "period_start"],
                name="meterperiod_repair_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "coverage_state__in",
                        [
                            "unknown",
                            "complete",
                            "partial",
                            "empty",
                            "withdrawn",
                            "unresolved_conflict",
                        ],
                    )
                ),
                name="meterperiod_coverage_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.UniqueConstraint(
                fields=("collection", "period_start", "period_end"),
                name="meterperiod_collection_period_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(("period_end__gte", models.F("period_start"))),
                name="meterperiod_bounds_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterperiod",
            constraint=models.CheckConstraint(
                condition=models.Q(("repair_nights_used__lte", 3)), name="meterperiod_budget_chk"
            ),
        ),
        migrations.AddIndex(
            model_name="meterrequirement",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="meterrequirement_due_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="meterrequirement",
            index=models.Index(
                condition=models.Q(("active_meter_request__isnull", False)),
                fields=["active_meter_request"],
                name="meterrequirement_req_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "reason__in",
                        [
                            "initial",
                            "reopen",
                            "nightly",
                            "repair",
                            "publication_recheck",
                            "withdrawal_recheck",
                            "incident_recheck",
                        ],
                    )
                ),
                name="meterrequirement_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "running",
                            "completed",
                            "completed_partial",
                            "completed_empty",
                            "failed",
                            "superseded",
                        ],
                    )
                ),
                name="meterrequirement_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "ok_complete",
                            "ok_partial",
                            "ok_empty",
                            "page_received",
                            "signed_in",
                            "rate_limited",
                            "credentials_missing",
                            "credentials_rejected",
                            "retry_window_expired",
                            "timeout",
                            "network",
                            "slow_body",
                            "http_5xx",
                            "http_4xx",
                            "invalid_pagination",
                            "response_changed",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                        ],
                    )
                ),
                name="meterrequirement_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        [
                            "",
                            "sign_in",
                            "plant_list",
                            "units_by_plant",
                            "units_by_org",
                            "organization_list",
                            "unit_check",
                            "plan",
                            "realtime_directory",
                            "settlement_directory",
                            "realtime_generation",
                            "settlement_injection",
                        ],
                    )
                ),
                name="meterrequirement_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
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
                name="meterrequirement_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status", "running"), ("active_meter_request__isnull", True), _connector="OR"
                ),
                name="meterrequirement_active_req_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.CheckConstraint(
                condition=models.Q(("check_key", ""), _negated=True),
                name="meterrequirement_key_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.UniqueConstraint(
                fields=("period", "check_key"), name="meterrequirement_period_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequirement",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=("period",),
                name="meterrequirement_one_open_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="metersubscription",
            index=models.Index(fields=["collection", "active"], name="metersubscription_col_idx"),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("source_kind__in", ["realtime_generation", "settlement_injection"])
                ),
                name="metersubscription_source_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.UniqueConstraint(
                fields=("connection", "meter_period_start", "source_kind"),
                name="metersubscription_conn_run_kind_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersubscription",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_floor_day__lte", models.F("entry_market_day")),
                    ("meter_period_start__gte", 1),
                ),
                name="metersubscription_entry_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(("call_kind__in", ["data_page", "sign_in"])),
                name="metertransmission_call_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "reserved",
                            "armed",
                            "settled",
                            "expired_in_flight",
                            "cancelled_unsent",
                            "abandoned_unsent",
                        ],
                    )
                ),
                name="metertransmission_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome_code__in",
                        [
                            "",
                            "ok_complete",
                            "ok_partial",
                            "ok_empty",
                            "page_received",
                            "signed_in",
                            "rate_limited",
                            "credentials_missing",
                            "credentials_rejected",
                            "retry_window_expired",
                            "timeout",
                            "network",
                            "slow_body",
                            "http_5xx",
                            "http_4xx",
                            "invalid_pagination",
                            "response_changed",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                        ],
                    )
                ),
                name="metertransmission_outcome_code_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.UniqueConstraint(
                fields=("requirement", "generation", "call_kind", "page_number"),
                name="metertransmission_page_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("armed_at__isnull", True),
                        ("claim_expires_at__isnull", True),
                        ("status__in", ["reserved", "abandoned_unsent", "cancelled_unsent"]),
                    ),
                    models.Q(
                        ("armed_at__isnull", False),
                        ("claim_expires_at__gt", models.F("armed_at")),
                        ("claim_expires_at__isnull", False),
                        ("status__in", ["armed", "expired_in_flight", "settled"]),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_arming_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("settled_at__isnull", False),
                        ("status", "settled"),
                        models.Q(("outcome_code", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("status", "settled"), _negated=True),
                        ("http_status__isnull", True),
                        ("outcome_code", ""),
                        ("settled_at__isnull", True),
                        ("stored_receipt__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_result_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metertransmission",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("expired_at__isnull", False), ("status", "expired_in_flight")),
                    ("status", "settled"),
                    models.Q(
                        models.Q(("status", "expired_in_flight"), _negated=True),
                        ("expired_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="metertransmission_expiry_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="meterincident",
            index=models.Index(fields=["resolved_at", "opened_at"], name="meterincident_open_idx"),
        ),
        migrations.AddConstraint(
            model_name="meterincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "fault_kind__in",
                        [
                            "response_changed",
                            "invalid_pagination",
                            "identity_mismatch",
                            "response_too_large",
                            "unsafe_response",
                            "repair_exhausted",
                            "directory_omitted",
                            "directory_ambiguous",
                            "directory_contradiction",
                            "withdrawal_conflict",
                        ],
                    )
                ),
                name="meterincident_fault_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterincident",
            constraint=models.UniqueConstraint(
                condition=models.Q(("resolved_at__isnull", True)),
                fields=("collection", "period", "required_edition", "fault_kind"),
                name="meterincident_open_scope_uniq",
                nulls_distinct=False,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="epiascollectionjob", name="epiascollectionjob_slot_uniq"
        ),
        migrations.RunPython(migrations.RunPython.noop, _dedupe_slots_for_rollback),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("subscription__isnull", True),
                    models.Q(("status", "superseded"), _negated=True),
                ),
                fields=(
                    "connection",
                    "connection_revision",
                    "configuration",
                    "source_kind",
                    "target_date",
                    "scheduled_for",
                ),
                name="epiascollectionjob_slot_uniq",
            ),
        ),
        *schema_objects.operations("metering", "0024_meter_collection"),
    )
