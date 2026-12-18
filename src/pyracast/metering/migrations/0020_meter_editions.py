from typing import ClassVar

import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0019_official_schedule_knowledge"),
        ("plants", "0034_production_import_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="MeterReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("admitted", "Admitted"),
                            ("quarantined_conflict", "Conflict"),
                            ("quarantined_destructive", "Destructive"),
                            ("invalid_response", "Invalid"),
                            ("interrupted", "Interrupted"),
                            ("rate_limited", "Rate Limited"),
                            ("credentials_failed", "Credentials"),
                            ("transport_failed", "Transport"),
                        ],
                        max_length=32,
                    ),
                ),
                ("acquired_at", models.DateTimeField()),
                ("recorded_at", models.DateTimeField()),
                ("http_status", models.PositiveSmallIntegerField(null=True)),
                (
                    "call_name",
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
                        default="",
                        max_length=20,
                    ),
                ),
                ("call_status", models.CharField(blank=True, default="", max_length=12)),
                ("retryable", models.BooleanField(default=False)),
                ("error_code", models.CharField(blank=True, default="", max_length=64)),
                ("retry_after_seconds", models.PositiveBigIntegerField(null=True)),
                ("pages", models.JSONField(default=list)),
                ("page_count", models.PositiveIntegerField(default=0)),
                ("total_bytes", models.PositiveBigIntegerField(default=0)),
                ("received_item_count", models.PositiveIntegerField(default=0)),
                ("pages_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("supplied_revision", models.CharField(blank=True, default="", max_length=150)),
                (
                    "candidate_content_sha256",
                    models.CharField(blank=True, default="", max_length=64),
                ),
                ("candidate_readings", models.JSONField(null=True)),
                ("candidate_raw_items", models.JSONField(null=True)),
                ("quarantine_reason", models.CharField(blank=True, default="", max_length=64)),
            ],
        ),
        migrations.CreateModel(
            name="MeterRequest",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "provider",
                    models.CharField(choices=[("epias", "Epias")], default="epias", max_length=16),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("market_zone", models.CharField(max_length=64)),
                ("provider_identifier", models.BigIntegerField()),
                ("wire_start_day", models.DateField()),
                ("wire_end_day", models.DateField()),
                ("period_start", models.DateTimeField()),
                ("period_end", models.DateTimeField()),
                ("normalization_contract", models.CharField(max_length=40)),
                ("request_uuid", models.UUIDField(unique=True)),
                ("endpoint", models.URLField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("directory_matched_at", models.DateTimeField(null=True)),
                ("directory_edition_ref", models.CharField(blank=True, default="", max_length=160)),
                ("requested_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="MeterSend",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveIntegerField()),
                (
                    "call_kind",
                    models.CharField(
                        choices=[
                            ("sign_in", "Sign In"),
                            ("realtime_generation", "Realtime Generation"),
                            ("settlement_injection", "Settlement Injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("page_number", models.PositiveIntegerField(null=True)),
                ("page_size", models.PositiveIntegerField(null=True)),
                ("started_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="MeterWithdrawal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("notice_reference", models.CharField(max_length=256)),
                ("notice_sha256", models.CharField(max_length=64)),
                ("reason", models.CharField(max_length=512)),
                ("effective_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="MeterEdition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "provider",
                    models.CharField(choices=[("epias", "Epias")], default="epias", max_length=16),
                ),
                (
                    "product",
                    models.CharField(
                        choices=[
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=30,
                    ),
                ),
                ("market_zone", models.CharField(max_length=64)),
                ("provider_identifier", models.BigIntegerField()),
                ("wire_start_day", models.DateField()),
                ("wire_end_day", models.DateField()),
                ("period_start", models.DateTimeField()),
                ("period_end", models.DateTimeField()),
                ("normalization_contract", models.CharField(max_length=40)),
                ("edition_key", models.CharField(max_length=160)),
                ("supplied_revision", models.CharField(blank=True, default="", max_length=150)),
                ("content_sha256", models.CharField(max_length=64)),
                (
                    "energy_unit",
                    models.CharField(choices=[("MWh", "Mwh")], default="MWh", max_length=8),
                ),
                ("readings", models.JSONField()),
                ("raw_items", models.JSONField()),
                ("expected_hours", models.PositiveIntegerField()),
                ("reported_hours", models.PositiveIntegerField()),
                ("period_complete", models.BooleanField()),
                ("day_completeness", models.JSONField()),
                ("first_acquired_at", models.DateTimeField()),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=[
                            "provider",
                            "product",
                            "market_zone",
                            "provider_identifier",
                            "period_start",
                            "period_end",
                        ],
                        name="meteredition_period_idx",
                    )
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("provider__in", ["epias"])),
                        name="meteredition_provider_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("product__in", ["realtime_generation", "settlement_injection"])
                        ),
                        name="meteredition_product_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("period_end__gt", models.F("period_start")),
                            ("provider_identifier__gt", 0),
                            ("wire_end_day__gte", models.F("wire_start_day")),
                            models.Q(("market_zone", ""), _negated=True),
                            models.Q(("normalization_contract", ""), _negated=True),
                            models.Q(
                                ("product", "settlement_injection"),
                                ("wire_end_day", models.F("wire_start_day")),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_period_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("energy_unit__in", ["MWh"])),
                        name="meteredition_energy_unit_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("content_sha256__regex", "^[0-9a-f]{64}$"),
                            models.Q(
                                models.Q(
                                    (
                                        "edition_key",
                                        django.db.models.functions.text.Concat(
                                            models.Value("content:"), "content_sha256"
                                        ),
                                    ),
                                    ("supplied_revision", ""),
                                ),
                                models.Q(
                                    models.Q(("supplied_revision", ""), _negated=True),
                                    (
                                        "edition_key",
                                        django.db.models.functions.text.Concat(
                                            models.Value("supplied:"), "supplied_revision"
                                        ),
                                    ),
                                ),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_key_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("expected_hours__gt", 0),
                            ("reported_hours__lte", models.F("expected_hours")),
                            models.Q(
                                ("period_complete", False),
                                ("reported_hours", models.F("expected_hours")),
                                _connector="OR",
                            ),
                        ),
                        name="meteredition_coverage_chk",
                    ),
                    models.UniqueConstraint(
                        fields=(
                            "provider",
                            "product",
                            "market_zone",
                            "provider_identifier",
                            "period_start",
                            "period_end",
                            "normalization_contract",
                            "edition_key",
                        ),
                        name="meteredition_natural_key_uniq",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="MeterPublication",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("available_at", models.DateTimeField()),
                (
                    "edition",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="publication",
                        to="metering.meteredition",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="epiassnapshot",
            name="meter_publication",
            field=models.ForeignKey(
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.meterpublication",
            ),
        ),
        migrations.AddIndex(
            model_name="epiassnapshot",
            index=models.Index(fields=["meter_publication"], name="epiassnapshot_pub_idx"),
        ),
        migrations.AddField(
            model_name="meterreceipt",
            name="conflicting_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.meteredition",
            ),
        ),
        migrations.AddField(
            model_name="meterreceipt",
            name="edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="receipts",
                to="metering.meteredition",
            ),
        ),
        migrations.AddField(
            model_name="meterpublication",
            name="receipt",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.meterreceipt"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider__in", ["epias"])), name="meterrequest_provider_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("product__in", ["realtime_generation", "settlement_injection"])
                ),
                name="meterrequest_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("period_end__gt", models.F("period_start")),
                    ("provider_identifier__gt", 0),
                    ("wire_end_day__gte", models.F("wire_start_day")),
                    models.Q(("market_zone", ""), _negated=True),
                    models.Q(("normalization_contract", ""), _negated=True),
                    models.Q(
                        ("product", "settlement_injection"),
                        ("wire_end_day", models.F("wire_start_day")),
                        _connector="OR",
                    ),
                ),
                name="meterrequest_period_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterrequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("endpoint", ""), _negated=True),
                    models.Q(
                        models.Q(
                            ("directory_edition_ref", ""),
                            ("directory_matched_at__isnull", True),
                            ("eic", ""),
                        ),
                        models.Q(
                            models.Q(("eic", ""), _negated=True),
                            ("directory_matched_at__isnull", False),
                        ),
                        _connector="OR",
                    ),
                ),
                name="meterrequest_identity_chk",
            ),
        ),
        migrations.AddField(
            model_name="meterreceipt",
            name="request",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="receipt",
                to="metering.meterrequest",
            ),
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="active_meter_request",
            field=models.ForeignKey(
                db_index=False,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.meterrequest",
            ),
        ),
        migrations.AddIndex(
            model_name="epiascollectionjob",
            index=models.Index(
                condition=models.Q(("active_meter_request__isnull", False)),
                fields=["active_meter_request"],
                name="epiascollectionjob_req_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status", "running"), ("active_meter_request__isnull", True), _connector="OR"
                ),
                name="epiascollectionjob_active_req_chk",
            ),
        ),
        migrations.AddField(
            model_name="metersend",
            name="request",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.meterrequest"
            ),
        ),
        migrations.AddField(
            model_name="meterwithdrawal",
            name="edition",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="withdrawals",
                to="metering.meteredition",
            ),
        ),
        migrations.AddField(
            model_name="meterwithdrawal",
            name="recorded_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "outcome__in",
                        [
                            "admitted",
                            "quarantined_conflict",
                            "quarantined_destructive",
                            "invalid_response",
                            "interrupted",
                            "rate_limited",
                            "credentials_failed",
                            "transport_failed",
                        ],
                    )
                ),
                name="meterreceipt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "call_name__in",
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
                name="meterreceipt_call_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.UniqueConstraint(
                fields=("id", "edition"), name="meterreceipt_id_edition_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    ),
                    models.Q(
                        models.Q(("call_name", ""), ("call_status", "")),
                        models.Q(
                            models.Q(("call_status", ""), _negated=True),
                            models.Q(("call_name", ""), _negated=True),
                        ),
                        _connector="OR",
                    ),
                ),
                name="meterreceipt_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("edition__isnull", False), ("outcome", "admitted")),
                    models.Q(
                        models.Q(("outcome", "admitted"), _negated=True), ("edition__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="meterreceipt_edition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterreceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("candidate_content_sha256__regex", "^[0-9a-f]{64}$"),
                        ("candidate_raw_items__isnull", False),
                        ("candidate_readings__isnull", False),
                        ("conflicting_edition__isnull", False),
                        ("outcome__in", ("quarantined_conflict", "quarantined_destructive")),
                        models.Q(("quarantine_reason", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(
                            ("outcome__in", ("quarantined_conflict", "quarantined_destructive")),
                            _negated=True,
                        ),
                        ("candidate_content_sha256", ""),
                        ("candidate_raw_items__isnull", True),
                        ("candidate_readings__isnull", True),
                        ("conflicting_edition__isnull", True),
                        ("quarantine_reason", ""),
                    ),
                    _connector="OR",
                ),
                name="meterreceipt_candidate_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("call_kind__in", ["sign_in", "realtime_generation", "settlement_injection"])
                ),
                name="metersend_call_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.UniqueConstraint(
                fields=("request", "sequence"), name="metersend_request_sequence_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.UniqueConstraint(
                condition=models.Q(("page_number__isnull", False)),
                fields=("request", "call_kind", "page_number"),
                name="metersend_request_page_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="metersend",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("sequence__gt", 0),
                    models.Q(
                        models.Q(
                            ("call_kind", "sign_in"),
                            ("page_number__isnull", True),
                            ("page_size__isnull", True),
                        ),
                        models.Q(
                            models.Q(("call_kind", "sign_in"), _negated=True),
                            ("page_number__gt", 0),
                            ("page_number__isnull", False),
                            models.Q(
                                ("page_size__isnull", True), ("page_size__gt", 0), _connector="OR"
                            ),
                        ),
                        _connector="OR",
                    ),
                ),
                name="metersend_page_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="meterwithdrawal",
            index=models.Index(
                fields=["edition", "effective_at"], name="meterwithdrawal_ed_eff_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="meterwithdrawal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_at__gt", models.F("starts_at")),
                    ("notice_sha256__regex", "^[0-9a-f]{64}$"),
                    models.Q(("reason", ""), _negated=True),
                    models.Q(("notice_reference", ""), _negated=True),
                ),
                name="meterwithdrawal_notice_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="meterwithdrawal",
            constraint=models.UniqueConstraint(
                fields=("edition", "starts_at", "ends_at", "notice_reference", "notice_sha256"),
                name="meterwithdrawal_idempotent_uniq",
            ),
        ),
        *schema_objects.operations("metering", "0020_meter_editions"),
    ]
