from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import stored_rows

MARKET_CALLS = [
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
]
MARKET_CALL_VALUES = ["", *(value for value, _ in MARKET_CALLS)]


def seed_market_account(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, schema_editor, "metering.MarketAccount").create(pk=1)


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("metering", "0011_official_schedule_job_refused_call"),
        ("plants", "0019_declaration"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="EicLookup",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("parameters_revision", models.PositiveIntegerField()),
                ("eic", models.CharField(max_length=16)),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("matched", "Matched"),
                            ("not_found", "Not found"),
                            ("ambiguous", "Ambiguous"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=12,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField(null=True)),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("epias_name", models.CharField(blank=True, max_length=300)),
                ("candidates", models.JSONField(default=list)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("available_at", models.DateTimeField()),
                ("looked_up_at", models.DateTimeField(null=True)),
                ("retired_at", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("last_call", models.CharField(blank=True, choices=MARKET_CALLS, max_length=24)),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
                ("manual_only", models.BooleanField(default=False)),
                ("manual_error", models.CharField(blank=True, max_length=60)),
                ("manual_candidates", models.JSONField(default=list)),
            ],
        ),
        migrations.CreateModel(
            name="EicVerification",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "action",
                    models.CharField(
                        choices=[("connect", "Connect"), ("reconnect", "Reconnect")], max_length=10
                    ),
                ),
                ("parameters_revision", models.PositiveIntegerField()),
                ("connection_revision", models.PositiveIntegerField(null=True)),
                ("expected_eic", models.CharField(max_length=16)),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("settlement_plant_id", models.PositiveBigIntegerField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("available_at", models.DateTimeField()),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("last_call", models.CharField(blank=True, choices=MARKET_CALLS, max_length=24)),
                ("last_call_status", models.CharField(blank=True, max_length=12)),
            ],
        ),
        migrations.CreateModel(
            name="MarketAccount",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("kind", models.CharField(blank=True, default="", max_length=32)),
                ("work_id", models.PositiveBigIntegerField(null=True)),
                ("reserved_until", models.DateTimeField(null=True)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("provider_pause_until", models.DateTimeField(null=True)),
                (
                    "last_call",
                    models.CharField(
                        blank=True,
                        choices=MARKET_CALLS,
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
            ],
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=MARKET_CALLS,
                default="",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="last_call_status",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="disconnected_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="reconnect_required",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="settlement_candidates",
            field=models.JSONField(default=list),
        ),
        migrations.AddField(
            model_name="schedulediscoveryjob",
            name="last_call",
            field=models.CharField(
                blank=True,
                choices=MARKET_CALLS,
                default="",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="schedulediscoveryjob",
            name="last_call_status",
            field=models.CharField(blank=True, default="", max_length=12),
        ),
        migrations.AlterField(
            model_name="epiasconnection",
            name="connected_by",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        MARKET_CALL_VALUES,
                    )
                ),
                name="epiascollectionjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="epiascollectionjob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="epiascollectionjob_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        MARKET_CALL_VALUES,
                    )
                ),
                name="schedulediscoveryjob_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="schedulediscoveryjob_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulediscoveryjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="schedulediscoveryjob_last_call_pair_chk",
            ),
        ),
        migrations.AddField(
            model_name="eiclookup",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddField(
            model_name="eicverification",
            name="lookup",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="verification",
                to="metering.eiclookup",
            ),
        ),
        migrations.AddField(
            model_name="eicverification",
            name="operator",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(("pk", 1)), name="marketaccount_singleton_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("lease_expires_at__isnull", True), ("lease_token__isnull", True)),
                    models.Q(("lease_expires_at__isnull", False), ("lease_token__isnull", False)),
                    _connector="OR",
                ),
                name="marketaccount_paired_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call__in",
                        MARKET_CALL_VALUES,
                    )
                ),
                name="marketaccount_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="marketaccount_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketaccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="marketaccount_last_call_pair_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="eiclookup",
            index=models.Index(
                condition=models.Q(
                    ("manual_only", False), ("outcome", "pending"), ("retired_at__isnull", True)
                ),
                fields=["available_at", "id"],
                name="eiclookup_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.UniqueConstraint(
                fields=("plant", "parameters_revision"), name="eiclookup_declaration_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["pending", "matched", "not_found", "ambiguous", "failed"])
                ),
                name="eiclookup_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("eic__regex", "^[A-Z0-9-]{16}$"), ("parameters_revision__gte", 1)
                ),
                name="eiclookup_declaration_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("lease_expires_at__isnull", True), ("lease_token__isnull", True)),
                    models.Q(("lease_expires_at__isnull", False), ("lease_token__isnull", False)),
                    _connector="OR",
                ),
                name="eiclookup_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="eiclookup_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="eiclookup_refusal_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("outcome", "matched"), _negated=True),
                    models.Q(("provider_plant_id__gte", 1), ("provider_plant_id__isnull", False)),
                    _connector="OR",
                ),
                name="eiclookup_matched_plant_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("manual_only", False),
                    models.Q(("lease_token__isnull", True), ("provider_plant_id__isnull", True)),
                    _connector="OR",
                ),
                name="eiclookup_manual_only_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="eicverification",
            index=models.Index(fields=["available_at", "id"], name="eicverification_due_idx"),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(("action__in", ["connect", "reconnect"])),
                name="eicverification_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_eic__regex", "^[A-Z0-9-]{16}$"),
                    ("parameters_revision__gte", 1),
                    ("provider_plant_id__gte", 1),
                    models.Q(
                        ("settlement_plant_id__isnull", True),
                        ("settlement_plant_id__gte", 1),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(("action", "connect"), ("connection_revision__isnull", True)),
                        models.Q(
                            ("connection_revision__gte", 1), ("connection_revision__isnull", False)
                        ),
                        _connector="OR",
                    ),
                ),
                name="eicverification_identity_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("lease_expires_at__isnull", True), ("lease_token__isnull", True)),
                    models.Q(("lease_expires_at__isnull", False), ("lease_token__isnull", False)),
                    _connector="OR",
                ),
                name="eicverification_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="eicverification_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="eicverification_refusal_status_chk",
            ),
        ),
        migrations.AddField(
            model_name="eiclookup",
            name="manual_last_call",
            field=models.CharField(blank=True, choices=MARKET_CALLS, max_length=24),
        ),
        migrations.AddField(
            model_name="eiclookup",
            name="manual_last_call_status",
            field=models.CharField(blank=True, max_length=12),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("manual_last_call", ""), ("manual_last_call_status", "")),
                    models.Q(
                        models.Q(("manual_last_call", ""), _negated=True),
                        models.Q(("manual_last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="eiclookup_manual_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call__in=MARKET_CALL_VALUES),
                name="eiclookup_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eiclookup",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_last_call__in=MARKET_CALL_VALUES),
                name="eiclookup_manual_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call__in=MARKET_CALL_VALUES),
                name="eicverification_last_call_chk",
            ),
        ),
        migrations.RunPython(seed_market_account, migrations.RunPython.noop),
    ]
