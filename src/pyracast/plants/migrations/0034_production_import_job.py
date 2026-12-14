import uuid
from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


def guard_reverse_mw_production_imports(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM plants_productionimport WHERE unit = 'MW'")
        count = cursor.fetchone()[0]
    if count:
        raise ValueError(f"Cannot reverse plants 0034 with {count} MW imports")


def guard_reverse_production_imported_events(
    apps: Apps, schema_editor: BaseDatabaseSchemaEditor
) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            "SELECT COUNT(*) FROM plants_plantevent WHERE action = 'production_imported'"
        )
        count = cursor.fetchone()[0]
    if count:
        raise ValueError(f"Cannot reverse plants 0034 with {count} production_imported events")


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0033_production_observation_basis_and_import"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ProductionImportJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("import_key", models.UUIDField(default=uuid.uuid4)),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        max_length=20,
                    ),
                ),
                ("code_run", models.PositiveIntegerField()),
                ("capacity_revision", models.PositiveIntegerField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("uploaded", "Uploaded"),
                            ("analysing", "Analysing"),
                            ("review", "Review"),
                            ("queued", "Queued"),
                            ("writing", "Writing"),
                            ("succeeded", "Succeeded"),
                            ("stopped", "Stopped"),
                            ("refused", "Refused"),
                            ("cancelled", "Cancelled"),
                            ("expired", "Expired"),
                        ],
                        default="uploaded",
                        max_length=16,
                    ),
                ),
                ("file_name", models.CharField(max_length=255)),
                ("file_sha256", models.CharField(max_length=64)),
                ("file_size", models.PositiveIntegerField()),
                (
                    "file_format",
                    models.CharField(choices=[("csv", "Csv"), ("xlsx", "Xlsx")], max_length=4),
                ),
                ("file_bytes", models.BinaryField(blank=True, null=True)),
                (
                    "file_unit",
                    models.CharField(
                        blank=True,
                        choices=[("MWh", "MWh"), ("kWh", "kWh"), ("kW", "kW"), ("MW", "MW")],
                        default="",
                        max_length=8,
                    ),
                ),
                ("interval_minutes", models.PositiveSmallIntegerField(blank=True, null=True)),
                ("answers", models.JSONField(default=dict)),
                ("review_version", models.PositiveIntegerField(default=1)),
                ("review", models.JSONField(default=dict)),
                ("refused_csv_gz", models.BinaryField(blank=True, null=True)),
                ("progress", models.JSONField(default=dict)),
                ("day_cursor", models.DateField(blank=True, null=True)),
                ("cutoff_at", models.DateTimeField()),
                ("reviewed_at", models.DateTimeField(blank=True, null=True)),
                ("reviewed_observation_id", models.PositiveBigIntegerField(blank=True, null=True)),
                (
                    "stop_reason",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("basis_changed", "Basis Changed"),
                            ("code_run_changed", "Code Run Changed"),
                            ("configuration_changed", "Configuration Changed"),
                            ("capacity_changed", "Capacity Changed"),
                            ("revisions_changed", "Revisions Changed"),
                            ("file_refused", "File Refused"),
                            ("no_valid_rows", "No Valid Rows"),
                            ("attempts_exhausted", "Attempts Exhausted"),
                            ("cancelled", "Cancelled"),
                            ("trashed", "Trashed"),
                            ("expired", "Expired"),
                        ],
                        default="",
                        max_length=32,
                    ),
                ),
                ("lease_token", models.UUIDField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("fenced_token", models.UUIDField(blank=True, null=True)),
                ("fenced_until", models.DateTimeField(blank=True, null=True)),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("available_at", models.DateTimeField()),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("failures", models.PositiveSmallIntegerField(default=0)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("expires_at", models.DateTimeField()),
                ("confirmed_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="plantevent",
            name="plantevent_action_chk",
        ),
        migrations.RemoveConstraint(
            model_name="productionimport",
            name="productionimport_unit_chk",
        ),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse_mw_production_imports),
        migrations.RunPython(migrations.RunPython.noop, guard_reverse_production_imported_events),
        migrations.AlterField(
            model_name="plantevent",
            name="action",
            field=models.CharField(
                choices=[
                    ("capacity_changed", "Capacity changed"),
                    ("submission_saved", "Submission saved"),
                    ("configuration_created", "Technical details revision created"),
                    ("plant_renamed", "Plant renamed"),
                    ("observations_imported", "Observations imported"),
                    ("production_imported", "Production imported"),
                    ("production_changed", "Production changed"),
                    ("epias_connected", "EPIAS connected"),
                    ("epias_disconnected", "EPIAS disconnected"),
                    ("calibration_requested", "Calibration requested"),
                    ("calibration_scheduled", "Calibration scheduled"),
                    ("calibration_completed", "Calibration completed"),
                    ("calibration_activated", "Calibration activated"),
                    ("calibration_automatically_activated", "Calibration automatically activated"),
                    ("calibration_reset", "Calibration reset"),
                    ("calibration_automation_enabled", "Automatic calibration enabled"),
                    ("calibration_automation_disabled", "Automatic calibration disabled"),
                    ("calibration_automatic_skipped", "Automatic calibration skipped"),
                    ("outage_history_rechecked", "Outage history rechecked"),
                    ("plan_link_started", "Plan link started"),
                    ("plan_link_reverified", "Plan link checked again"),
                    ("plan_link_ended", "Plan link ended"),
                    ("plan_link_revoked", "Plan link removed"),
                    ("plan_basis_confirmed", "What the plan measures was confirmed"),
                    ("plant_code_proposed", "EIC code proposed"),
                    ("plant_code_proposal_withdrawn", "EIC code proposal withdrawn"),
                    ("plant_code_changed", "EIC code changed"),
                    ("plant_code_removed", "EIC code removed"),
                    ("regime_changed", "Licence and sales changed"),
                    ("regime_evidence_recorded", "Licence or connection evidence recorded"),
                ],
                max_length=50,
            ),
        ),
        migrations.AlterField(
            model_name="productionimport",
            name="unit",
            field=models.CharField(
                choices=[("MWh", "MWh"), ("kWh", "kWh"), ("kW", "kW"), ("MW", "MW")], max_length=8
            ),
        ),
        migrations.AddConstraint(
            model_name="plantevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "action__in",
                        [
                            "capacity_changed",
                            "submission_saved",
                            "configuration_created",
                            "plant_renamed",
                            "observations_imported",
                            "production_imported",
                            "production_changed",
                            "epias_connected",
                            "epias_disconnected",
                            "calibration_requested",
                            "calibration_scheduled",
                            "calibration_completed",
                            "calibration_activated",
                            "calibration_automatically_activated",
                            "calibration_reset",
                            "calibration_automation_enabled",
                            "calibration_automation_disabled",
                            "calibration_automatic_skipped",
                            "outage_history_rechecked",
                            "plan_link_started",
                            "plan_link_reverified",
                            "plan_link_ended",
                            "plan_link_revoked",
                            "plan_basis_confirmed",
                            "plant_code_proposed",
                            "plant_code_proposal_withdrawn",
                            "plant_code_changed",
                            "plant_code_removed",
                            "regime_changed",
                            "regime_evidence_recorded",
                        ],
                    )
                ),
                name="plantevent_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(("unit__in", ["MWh", "kWh", "kW", "MW"])),
                name="productionimport_unit_chk",
            ),
        ),
        migrations.AddField(
            model_name="productionimportjob",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="productionimportjob",
            name="configuration",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantconfiguration"
            ),
        ),
        migrations.AddField(
            model_name="productionimportjob",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddField(
            model_name="productionimportjob",
            name="production_import",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="jobs",
                to="plants.productionimport",
            ),
        ),
        migrations.AddIndex(
            model_name="productionimportjob",
            index=models.Index(
                fields=["status", "available_at"], name="productionimportjob_avail_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="productionimportjob",
            index=models.Index(
                fields=["plant", "-created_at"], name="productionimportjob_plant_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "uploaded",
                            "analysing",
                            "review",
                            "queued",
                            "writing",
                            "succeeded",
                            "stopped",
                            "refused",
                            "cancelled",
                            "expired",
                        ],
                    )
                ),
                name="productionimportjob_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_format__in", ["csv", "xlsx"])),
                name="productionimportjob_file_format_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_unit__in", ["", "MWh", "kWh", "kW", "MW"])),
                name="productionimportjob_file_unit_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="productionimportjob_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "stop_reason__in",
                        [
                            "",
                            "basis_changed",
                            "code_run_changed",
                            "configuration_changed",
                            "capacity_changed",
                            "revisions_changed",
                            "file_refused",
                            "no_valid_rows",
                            "attempts_exhausted",
                            "cancelled",
                            "trashed",
                            "expired",
                        ],
                    )
                ),
                name="productionimportjob_stop_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["analysing", "writing"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["analysing", "writing"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="productionimportjob_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("fenced_token__isnull", True), ("fenced_until__isnull", True)),
                    models.Q(("fenced_token__isnull", False), ("fenced_until__isnull", False)),
                    _connector="OR",
                ),
                name="productionimportjob_fence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("reviewed_at__isnull", True), ("reviewed_observation_id__isnull", True)
                    ),
                    models.Q(
                        ("reviewed_at__isnull", False), ("reviewed_observation_id__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="productionimportjob_rsnap_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("status__in", ("succeeded", "stopped", "refused", "cancelled", "expired")),
                        _negated=True,
                    ),
                    ("file_bytes__isnull", True),
                    _connector="OR",
                ),
                name="productionimportjob_bytes_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("finished_at__isnull", False),
                        ("status__in", ("succeeded", "stopped", "refused", "cancelled", "expired")),
                    ),
                    models.Q(
                        ("finished_at__isnull", True),
                        ("status__in", ("uploaded", "analysing", "review", "queued", "writing")),
                    ),
                    _connector="OR",
                ),
                name="productionimportjob_done_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_sha256__regex", "^[0-9a-f]{64}$")),
                name="productionimportjob_sha_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("interval_minutes__isnull", True),
                    ("interval_minutes__in", (15, 30, 60)),
                    _connector="OR",
                ),
                name="productionimportjob_intv_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_size__range", (1, 7340032))),
                name="productionimportjob_size_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("review_version__gte", 1)), name="productionimportjob_rver_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("status__in", ("uploaded", "analysing", "review", "queued", "writing"))
                ),
                fields=("plant",),
                name="productionimportjob_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("status", "succeeded")),
                fields=("plant", "file_sha256"),
                name="productionimportjob_plant_sha_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.UniqueConstraint(
                fields=("plant", "import_key"), name="productionimportjob_plant_key_uniq"
            ),
        ),
        *schema_objects.operations("plants", "0034_production_import_job"),
    ]
