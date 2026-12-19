from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("metering", "0018_plant_code_proposal"),
        ("plants", "0034_production_import_job"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ScheduleKnowledge",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("sequence", models.PositiveBigIntegerField()),
                ("recorded_at", models.DateTimeField()),
                ("available_at", models.DateTimeField(null=True)),
                ("comparison_eic", models.CharField(max_length=16, null=True)),
                ("history_uncertain_before", models.DateTimeField(null=True)),
                (
                    "basis",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="knowledge",
                        to="metering.officialschedulebasis",
                    ),
                ),
                (
                    "configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "enabled_connection_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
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
        migrations.CreateModel(
            name="ScheduleReceipt",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                (
                    "completeness",
                    models.CharField(
                        choices=[("complete", "Complete"), ("incomplete", "Incomplete")],
                        max_length=12,
                    ),
                ),
                (
                    "outcome",
                    models.CharField(
                        choices=[
                            ("coherent", "Coherent"),
                            ("withheld", "Withheld"),
                            ("partial", "Partial"),
                        ],
                        max_length=12,
                    ),
                ),
                (
                    "proof_kind",
                    models.CharField(
                        choices=[
                            ("single_response", "Single Response"),
                            ("attested_edition", "Attested Edition"),
                            ("unproven", "Unproven"),
                        ],
                        max_length=20,
                    ),
                ),
                ("proof_edition", models.CharField(blank=True, default="", max_length=128)),
                ("retrieved_at", models.DateTimeField()),
                ("content_sha256", models.CharField(blank=True, default="", max_length=64)),
                ("unchanged", models.BooleanField(default=False)),
                ("recheck_requested_at", models.DateTimeField(null=True)),
                ("unit_evidence", models.JSONField(default=list)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "snapshot",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="receipts",
                        to="metering.officialschedulesnapshot",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ScheduleState",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("ends_before", models.DateField(null=True)),
                ("revoked_at", models.DateTimeField(null=True)),
                ("vetoed", models.BooleanField(default=False)),
                ("catalogue_contradicted_on", models.DateField(null=True)),
                ("pms_plant_id", models.PositiveBigIntegerField(null=True)),
                ("verified_units", models.JSONField(default=list)),
                ("uncertain_before", models.DateTimeField(null=True)),
                (
                    "knowledge",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="mapping_states",
                        to="metering.scheduleknowledge",
                    ),
                ),
                (
                    "mapping",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="states",
                        to="metering.officialschedulemapping",
                    ),
                ),
                (
                    "verified_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="metering.epiasconnectionrevision",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                fields=["plant", "available_at", "sequence"], name="scheduleknowledge_avail_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="scheduleknowledge",
            index=models.Index(
                condition=models.Q(("available_at__isnull", True)),
                fields=["plant", "sequence"],
                name="scheduleknowledge_pend_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.UniqueConstraint(
                fields=("plant", "sequence"), name="scheduleknowledge_plant_seq_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(("sequence__gte", 1)), name="scheduleknowledge_sequence_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("available_at__isnull", True),
                    ("available_at__gte", models.F("recorded_at")),
                    _connector="OR",
                ),
                name="scheduleknowledge_available_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="scheduleknowledge",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("comparison_eic__isnull", True),
                    ("comparison_eic", ""),
                    ("comparison_eic__regex", "^[A-Z0-9-]{16}$"),
                    _connector="OR",
                ),
                name="scheduleknowledge_eic_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulereceipt",
            index=models.Index(
                fields=["mapping", "target_date", "completeness", "retrieved_at"],
                name="schedulereceipt_day_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("completeness__in", ["complete", "incomplete"])),
                name="schedulereceipt_completeness_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(("outcome__in", ["coherent", "withheld", "partial"])),
                name="schedulereceipt_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("proof_kind__in", ["single_response", "attested_edition", "unproven"])
                ),
                name="schedulereceipt_proof_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("completeness", "complete"),
                        ("content_sha256__regex", "^[0-9a-f]{64}$"),
                        models.Q(
                            models.Q(
                                ("outcome", "coherent"),
                                ("proof_kind__in", ("single_response", "attested_edition")),
                                ("snapshot__isnull", False),
                            ),
                            models.Q(("outcome", "withheld"), ("proof_kind", "unproven")),
                            _connector="OR",
                        ),
                    ),
                    models.Q(
                        ("completeness", "incomplete"),
                        ("outcome", "partial"),
                        ("proof_kind", "unproven"),
                        ("snapshot__isnull", True),
                        ("unchanged", False),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_evidence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("proof_kind", "attested_edition"), ("proof_edition__regex", "\\S")),
                    models.Q(
                        models.Q(("proof_kind", "attested_edition"), _negated=True),
                        ("proof_edition", ""),
                    ),
                    _connector="OR",
                ),
                name="schedulereceipt_edition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulereceipt",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping", "target_date"),
                name="schedulereceipt_knowledge_day_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="schedulestate",
            index=models.Index(fields=["mapping", "knowledge"], name="schedulestate_mapping_idx"),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.UniqueConstraint(
                fields=("knowledge", "mapping"), name="schedulestate_knowledge_map_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="schedulestate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("vetoed", False), ("revoked_at__isnull", False), _connector="OR"
                ),
                name="schedulestate_vetoed_chk",
            ),
        ),
        *schema_objects.operations("metering", "0019_official_schedule_knowledge"),
    ]
