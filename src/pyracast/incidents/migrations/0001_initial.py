from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.plants.models


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("plants", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="PlantIncident",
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
                            ("inverter", "Inverter"),
                            ("panels", "Panels"),
                            ("maintenance", "Maintenance"),
                            ("grid", "Grid"),
                            ("price", "Price"),
                            ("other", "Other"),
                            ("multiple", "Multiple"),
                        ],
                        max_length=20,
                    ),
                ),
                ("title", models.CharField(max_length=200)),
                ("notes", models.CharField(blank=True, max_length=2000)),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField(null=True)),
                ("planned", models.BooleanField(db_default=False, default=False)),
                ("ended_from_production", models.BooleanField(db_default=False, default=False)),
                ("expected_return_on", models.DateField(null=True)),
                (
                    "effect",
                    models.CharField(
                        choices=[
                            ("plant_stopped", "Plant stopped"),
                            ("stations_out", "Inverter stations out"),
                            ("reduced_capacity", "Less panel capacity in service"),
                            ("unknown", "Effect unknown"),
                        ],
                        max_length=20,
                    ),
                ),
                (
                    "stations_out",
                    django.contrib.postgres.fields.ArrayField(
                        base_field=models.PositiveSmallIntegerField(), default=list
                    ),
                ),
                ("available_dc_mw", models.FloatField(null=True)),
                ("cancelled_at", models.DateTimeField(null=True)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("idempotency_key", models.UUIDField(null=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "declared_configuration",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantconfiguration"
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "updated_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OutageCandidate",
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
                            ("persistent_derating", "Persistent derating"),
                            ("full_stop", "Full stop"),
                        ],
                        max_length=24,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("ongoing", "Ongoing"),
                            ("recovered", "Recovered"),
                            ("stale", "Stale"),
                        ],
                        max_length=12,
                    ),
                ),
                (
                    "priority",
                    models.CharField(choices=[("yellow", "Yellow"), ("red", "Red")], max_length=6),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField(null=True)),
                ("observed_through", models.DateTimeField()),
                ("actual_mwh", models.FloatField()),
                ("expected_mwh", models.FloatField()),
                ("severity", models.FloatField()),
                ("evidence", models.JSONField()),
                ("evidence_start", models.DateTimeField()),
                ("evidence_end", models.DateTimeField()),
                ("evaluated_at", models.DateTimeField()),
                ("algorithm_version", models.CharField(max_length=80)),
                ("tracked_from", models.DateTimeField()),
                ("tracked_through", models.DateTimeField()),
                ("tracked_support", models.JSONField(default=list)),
                ("revision", models.PositiveIntegerField(default=1)),
                (
                    "review_status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("confirmed", "Confirmed"),
                            ("linked", "Linked"),
                            ("rejected", "Rejected"),
                        ],
                        default="pending",
                        max_length=12,
                    ),
                ),
                ("decision_reason", models.CharField(blank=True, max_length=2000)),
                ("reviewed_at", models.DateTimeField(null=True)),
                ("retired_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "reviewed_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "incident",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="incidents.plantincident",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="IncidentRevision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("snapshot", models.JSONField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "actor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "incident",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="revisions",
                        to="incidents.plantincident",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="StopDecision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                ("still_standing", models.BooleanField()),
                (
                    "verdict",
                    models.CharField(
                        choices=[
                            ("asked", "Asked"),
                            ("recorded", "A record or plan covers it"),
                            ("answered", "A person refused it before"),
                            ("open_question", "Another card asks already"),
                            ("price", "The market price was zero"),
                            ("shared_meter", "A battery or another source feeds the meter"),
                            ("older", "Older and smaller than those asked"),
                            ("light_missing", "Not proven: too few satellites"),
                            ("light_disputed", "Not proven: the satellites disagree"),
                            ("clock_doubted", "Not proven: the readings are shifted"),
                        ],
                        max_length=16,
                    ),
                ),
                ("evidence", models.JSONField()),
                ("engine_version", models.CharField(max_length=20)),
                ("decided_at", models.DateTimeField()),
                ("withdrawn_at", models.DateTimeField(null=True)),
                (
                    "candidate",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="stop_decision",
                        to="incidents.outagecandidate",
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
            name="OpenLossAnswer",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("answered_at", models.DateTimeField()),
                ("answered_on", models.DateField()),
                (
                    "actor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "revision",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="open_loss_answers",
                        to="incidents.incidentrevision",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("revision", "answered_on"),
                        name="openlossanswer_revision_answered_on_uniq",
                    )
                ],
            },
        ),
        migrations.CreateModel(
            name="OutageCandidateEvidence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                ("support", models.JSONField()),
                (
                    "candidate",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="incidents.outagecandidate"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("candidate", "revision"),
                        name="outagecandidateevidence_candidate_revision_uniq",
                    )
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantincident_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.UniqueConstraint(
                fields=("plant", "created_by", "idempotency_key"),
                name="plantincident_idempotency_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("cancelled_at__isnull", True), ("effect__in", ("plant_stopped", "unknown"))
                ),
                expressions=(
                    ("plant", "="),
                    ("planned", "="),
                    (
                        pyracast.plants.models.TsTzRange(
                            "starts_at",
                            "ends_at",
                            django.contrib.postgres.fields.ranges.RangeBoundary(),
                        ),
                        "&&",
                    ),
                ),
                name="plantincident_plant_interval_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_at__isnull", True),
                    ("ends_at__gt", models.F("starts_at")),
                    _connector="OR",
                ),
                name="plantincident_ends_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("planned", False),
                    models.Q(("effect", "plant_stopped"), ("ends_at__isnull", False)),
                    _connector="OR",
                ),
                name="plantincident_planned_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        ["inverter", "panels", "maintenance", "grid", "price", "other", "multiple"],
                    )
                ),
                name="plantincident_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("effect__in", ["plant_stopped", "stations_out", "reduced_capacity", "unknown"])
                ),
                name="plantincident_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("effect", "stations_out"),
                        models.Q(("stations_out", []), _negated=True),
                        ("available_dc_mw__isnull", True),
                    ),
                    models.Q(
                        models.Q(("stations_out", [])),
                        ("available_dc_mw__gt", 0),
                        ("available_dc_mw__isnull", False),
                        ("available_dc_mw__lt", float("inf")),
                        ("effect", "reduced_capacity"),
                    ),
                    models.Q(
                        models.Q(("stations_out", [])),
                        models.Q(("available_dc_mw__isnull", True)),
                        ("effect__in", ("plant_stopped", "unknown")),
                    ),
                    _connector="OR",
                ),
                name="plantincident_effect_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_return_on__isnull", True),
                    models.Q(
                        ("cancelled_at__isnull", True),
                        ("effect__in", ("stations_out", "reduced_capacity")),
                        ("ends_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantincident_expected_return_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ended_from_production", False),
                    models.Q(("effect", "plant_stopped"), ("ends_at__isnull", False)),
                    _connector="OR",
                ),
                name="plantincident_ended_from_production_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="outagecandidate",
            index=models.Index(
                fields=["plant", "kind", "tracked_from"], name="outagecandidate_identity_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["persistent_derating", "full_stop"])),
                name="outagecandidate_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(("status__in", ["ongoing", "recovered", "stale"])),
                name="outagecandidate_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(("priority__in", ["yellow", "red"])),
                name="outagecandidate_priority_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("review_status__in", ["pending", "confirmed", "linked", "rejected"])
                ),
                name="outagecandidate_review_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("evidence_end__lte", models.F("evaluated_at")),
                    ("evidence_start__lt", models.F("evidence_end")),
                    ("observed_through__lte", models.F("tracked_through")),
                    ("starts_at__lt", models.F("observed_through")),
                    ("tracked_from__lte", models.F("starts_at")),
                ),
                name="outagecandidate_evidence_interval_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("ends_at__gte", models.F("observed_through")),
                        ("ends_at__isnull", False),
                        ("status", "recovered"),
                    ),
                    models.Q(("ends_at__isnull", True), ("status__in", ("ongoing", "stale"))),
                    _connector="OR",
                ),
                name="outagecandidate_ends_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("actual_mwh__gte", 0),
                    ("actual_mwh__lt", float("inf")),
                    ("expected_mwh__gt", 0),
                    ("expected_mwh__lt", float("inf")),
                    ("severity__gte", 0),
                    ("severity__lte", 1),
                ),
                name="outagecandidate_energy_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("decision_reason", ""),
                        ("incident__isnull", True),
                        ("review_status", "pending"),
                        ("reviewed_at__isnull", True),
                        ("reviewed_by__isnull", True),
                    ),
                    models.Q(
                        ("reviewed_at__isnull", False),
                        ("reviewed_by__isnull", False),
                        models.Q(
                            models.Q(("incident__isnull", True), ("review_status", "rejected")),
                            models.Q(
                                ("decision_reason", ""),
                                ("incident__isnull", False),
                                ("review_status__in", ("confirmed", "linked")),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="outagecandidate_decision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("retired_at__isnull", True), ("review_status", "pending"), _connector="OR"
                ),
                name="outagecandidate_retired_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentrevision",
            constraint=models.UniqueConstraint(
                fields=("incident", "revision"), name="incidentrevision_incident_revision_uniq"
            ),
        ),
        migrations.AddIndex(
            model_name="stopdecision",
            index=models.Index(fields=["plant", "ends_at"], name="stopdecision_plant_idx"),
        ),
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "verdict__in",
                        [
                            "asked",
                            "recorded",
                            "answered",
                            "open_question",
                            "price",
                            "shared_meter",
                            "older",
                            "light_missing",
                            "light_disputed",
                            "clock_doubted",
                        ],
                    )
                ),
                name="stopdecision_verdict_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(("starts_at__lt", models.F("ends_at"))),
                name="stopdecision_interval_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="stopdecision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("candidate__isnull", False), ("verdict", "asked")),
                    models.Q(
                        models.Q(("verdict", "asked"), _negated=True), ("candidate__isnull", True)
                    ),
                    _connector="OR",
                ),
                name="stopdecision_candidate_chk",
            ),
        ),
        migrations.RunSQL(
            [
                """
ALTER TABLE incidents_plantincident
    ADD CONSTRAINT plantincident_declared_configuration_plant_fk
    FOREIGN KEY (declared_configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE incidents_outagecandidate
    ADD CONSTRAINT outagecandidate_incident_plant_fk
    FOREIGN KEY (incident_id, plant_id)
    REFERENCES incidents_plantincident (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
            ]
        ),
    ]
