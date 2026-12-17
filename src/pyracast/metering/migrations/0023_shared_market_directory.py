from typing import ClassVar

import django.db.models.deletion
import django.utils.timezone
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.models.functions import Coalesce

from pyracast import schema_objects
from pyracast.db import fire_deferred_checks


def initialize_directories(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = django.utils.timezone.now()
    heads = apps.get_model("metering", "DirectoryHead").objects
    for scope in ("realtime", "settlement"):
        heads.create(scope=scope, updated_at=now)
    proposals = apps.get_model("metering", "PlantCodeProposal").objects
    proposals.update(requested_at=Coalesce("proposed_at", "available_at"))
    proposals.filter(outcome="failed", retired_at__isnull=True).update(
        outcome="pending",
        requested_at=now,
        available_at=now,
        looked_up_at=None,
        provider_plant_id=None,
        settlement_plant_id=None,
        epias_name="",
        candidates=[],
        operator_verified=False,
    )
    proposals.filter(outcome="failed", retired_at__isnull=False).update(outcome="pending")
    apps.get_model("metering", "MarketAccount").objects.filter(
        kind__in=("look_up_eic", "refresh_settlement_directory")
    ).update(kind="", work_id=None, reserved_until=None, lease_token=None, lease_expires_at=None)
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("metering", "0022_meter_evidence"),
        ("plants", "0034_production_import_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="DirectoryContent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("content_sha256", models.CharField(max_length=64)),
                ("entry_count", models.PositiveIntegerField()),
                ("keyed_entry_count", models.PositiveIntegerField()),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryEdition",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("acquired_at", models.DateTimeField()),
                ("published_at", models.DateTimeField()),
                ("content_changed", models.BooleanField()),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryEntry",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("match_eic", models.CharField(blank=True, default="", max_length=100)),
                ("name", models.CharField(blank=True, default="", max_length=300)),
                ("short_name", models.CharField(max_length=300)),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryHead",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("updated_at", models.DateTimeField(default=django.utils.timezone.now)),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryNameNotice",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(blank=True, default="", max_length=100)),
                ("previous_name", models.CharField(max_length=300)),
                ("new_name", models.CharField(max_length=300)),
                ("recorded_at", models.DateTimeField()),
            ],
        ),
        migrations.CreateModel(
            name="DirectoryRefresh",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "scope",
                    models.CharField(
                        choices=[("realtime", "Realtime"), ("settlement", "Settlement")],
                        max_length=10,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("succeeded", "Succeeded"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("requested_at", models.DateTimeField()),
                ("available_at", models.DateTimeField()),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "last_error",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("retry_window_expired", "Retry window expired"),
                            ("attempts_exhausted", "Attempts exhausted"),
                            ("epias_provider_failure", "Epias provider failure"),
                            ("epias_credentials_missing", "EPIAS credentials missing"),
                            ("epias_credentials_rejected", "EPIAS credentials rejected"),
                            ("unpublished_data", "Unpublished data"),
                            ("partial_data", "Partial data"),
                            ("epias_response_changed", "Market response changed"),
                        ],
                        default="",
                        max_length=32,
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
                        default="",
                        max_length=20,
                    ),
                ),
                ("last_call_status", models.CharField(blank=True, default="", max_length=12)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_lease_chk",
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_refusal_pair_chk",
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_refusal_status_chk",
        ),
        migrations.RemoveConstraint(
            model_name="eicverification",
            name="eicverification_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_outcome_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_manual_last_call_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_lease_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_refusal_pair_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_refusal_status_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_manual_refusal_pair_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantcodeproposal",
            name="plantcodeproposal_manual_only_chk",
        ),
        migrations.RemoveIndex(
            model_name="eicverification",
            name="eicverification_due_idx",
        ),
        migrations.RenameField(
            model_name="eicverification",
            old_name="available_at",
            new_name="requested_at",
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="requested_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RunPython(initialize_directories, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="plantcodeproposal",
            name="requested_at",
            field=models.DateTimeField(default=django.utils.timezone.now),
        ),
        migrations.AlterField(
            model_name="plantcodeproposal",
            name="outcome",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("matched", "Matched"),
                    ("not_found", "Not found"),
                    ("ambiguous", "Ambiguous"),
                ],
                default="pending",
                max_length=12,
            ),
        ),
        migrations.AddIndex(
            model_name="eicverification",
            index=models.Index(fields=["requested_at", "id"], name="eicverification_due_idx"),
        ),
        migrations.AddConstraint(
            model_name="directorycontent",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directorycontent_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorycontent",
            constraint=models.UniqueConstraint(
                fields=("scope", "content_sha256"), name="directorycontent_scope_sha_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directorycontent",
            constraint=models.UniqueConstraint(
                fields=("id", "scope"), name="directorycontent_id_scope_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directorycontent",
            constraint=models.CheckConstraint(
                condition=models.Q(("content_sha256__regex", "^[0-9a-f]{64}$")),
                name="directorycontent_sha_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorycontent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("entry_count__gte", 1),
                    ("keyed_entry_count__gte", 1),
                    ("keyed_entry_count__lte", models.F("entry_count")),
                ),
                name="directorycontent_counts_chk",
            ),
        ),
        migrations.AddField(
            model_name="directoryedition",
            name="content",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.directorycontent"
            ),
        ),
        migrations.AddField(
            model_name="directoryedition",
            name="previous_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="realtime_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="settlement_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="realtime_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="settlement_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.directoryedition",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["pending", "matched", "not_found", "ambiguous"])
                ),
                name="plantcodeproposal_outcome_chk",
            ),
        ),
        migrations.AddField(
            model_name="directoryentry",
            name="content",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.directorycontent"
            ),
        ),
        migrations.AddField(
            model_name="directoryhead",
            name="current_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="directorynamenotice",
            name="edition",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="metering.directoryedition"
            ),
        ),
        migrations.AddField(
            model_name="directorynamenotice",
            name="previous_edition",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="metering.directoryedition",
            ),
        ),
        migrations.AddField(
            model_name="directoryrefresh",
            name="published_edition",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.directoryedition",
            ),
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="attempts",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="last_call",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="last_call_status",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="lease_expires_at",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="lease_token",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="manual_last_call",
        ),
        migrations.RemoveField(
            model_name="plantcodeproposal",
            name="manual_last_call_status",
        ),
        migrations.RemoveField(
            model_name="eicverification",
            name="attempts",
        ),
        migrations.RemoveField(
            model_name="eicverification",
            name="last_call",
        ),
        migrations.RemoveField(
            model_name="eicverification",
            name="last_call_status",
        ),
        migrations.RemoveField(
            model_name="eicverification",
            name="lease_expires_at",
        ),
        migrations.RemoveField(
            model_name="eicverification",
            name="lease_token",
        ),
        migrations.AddIndex(
            model_name="directoryedition",
            index=models.Index(
                fields=["scope", "-acquired_at", "-id"], name="directoryedition_scope_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryedition_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("previous_edition_id", models.F("id")), _negated=True),
                name="directoryedition_prev_diff_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryedition",
            constraint=models.CheckConstraint(
                condition=models.Q(("acquired_at__lte", models.F("published_at"))),
                name="directoryedition_times_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="directoryentry",
            index=models.Index(
                condition=models.Q(("match_eic", ""), _negated=True),
                fields=["content", "match_eic"],
                name="directoryentry_eic_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryentry_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.UniqueConstraint(
                fields=("content", "provider_plant_id"), name="directoryentry_content_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_plant_id__gte", 1)),
                name="directoryentry_plant_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryentry",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("short_name__regex", "\\S"),
                    models.Q(("scope", "realtime"), ("name__regex", "\\S"), _connector="OR"),
                ),
                name="directoryentry_names_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryhead",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryhead_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryhead",
            constraint=models.UniqueConstraint(fields=("scope",), name="directoryhead_scope_uniq"),
        ),
        migrations.AddIndex(
            model_name="directorynamenotice",
            index=models.Index(
                fields=["scope", "provider_plant_id", "-recorded_at"],
                name="directorynamenotice_id_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directorynamenotice_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.UniqueConstraint(
                fields=("edition", "provider_plant_id"), name="directorynamenotice_ed_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("provider_plant_id__gte", 1)),
                name="directorynamenotice_plant_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("previous_name", models.F("new_name")), _negated=True),
                    ("new_name__regex", "\\S"),
                    ("previous_name__regex", "\\S"),
                ),
                name="directorynamenotice_diff_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directorynamenotice",
            constraint=models.CheckConstraint(
                condition=models.Q(("edition", models.F("previous_edition")), _negated=True),
                name="directorynamenotice_ed_diff_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="directoryrefresh",
            index=models.Index(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=["available_at", "id"],
                name="directoryrefresh_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status__in", ("pending", "running"))),
                fields=("scope",),
                name="directoryrefresh_open_scope_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope__in", ["realtime", "settlement"])),
                name="directoryrefresh_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["pending", "running", "succeeded", "failed"])),
                name="directoryrefresh_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "retry_window_expired",
                            "attempts_exhausted",
                            "epias_provider_failure",
                            "epias_credentials_missing",
                            "epias_credentials_rejected",
                            "unpublished_data",
                            "partial_data",
                            "epias_response_changed",
                        ],
                    )
                ),
                name="directoryrefresh_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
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
                name="directoryrefresh_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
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
                name="directoryrefresh_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_call_status__regex",
                        "^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$",
                    )
                ),
                name="directoryrefresh_last_call_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("last_call", ""), ("last_call_status", "")),
                    models.Q(
                        models.Q(("last_call", ""), _negated=True),
                        models.Q(("last_call_status", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="directoryrefresh_last_call_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="directoryrefresh",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("finished_at__isnull", False),
                        ("last_error", ""),
                        ("published_edition__isnull", False),
                        ("status", "succeeded"),
                    ),
                    models.Q(
                        ("finished_at__isnull", False),
                        ("published_edition__isnull", True),
                        ("status", "failed"),
                        models.Q(("last_error", ""), _negated=True),
                    ),
                    models.Q(
                        ("finished_at__isnull", True),
                        ("published_edition__isnull", True),
                        ("status__in", ("pending", "running")),
                    ),
                    _connector="OR",
                ),
                name="directoryrefresh_terminal_chk",
            ),
        ),
        *schema_objects.operations("metering", "0023_shared_market_directory"),
    ]
