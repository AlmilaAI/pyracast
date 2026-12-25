from decimal import Decimal
from typing import ClassVar

import django.contrib.postgres.fields
import django.core.serializers.json
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("incidents", "0001_initial"),
        ("plants", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ChangeRequest",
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
                        choices=[("production", "Production"), ("incident", "Incident")],
                        max_length=20,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("approved", "Approved"),
                            ("rejected", "Rejected"),
                            ("withdrawn", "Withdrawn"),
                        ],
                        default="pending",
                        max_length=20,
                    ),
                ),
                ("proposer_membership_id", models.PositiveBigIntegerField()),
                ("idempotency_key", models.UUIDField()),
                ("reason", models.CharField(blank=True, max_length=500)),
                ("payload_sha256", models.CharField(max_length=64)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("closed_at", models.DateTimeField(null=True)),
                ("decision_reason", models.CharField(blank=True, max_length=500)),
                ("outcome_seen_at", models.DateTimeField(null=True)),
                (
                    "reviewed_context",
                    models.JSONField(
                        default=dict, encoder=django.core.serializers.json.DjangoJSONEncoder
                    ),
                ),
                (
                    "configuration",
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
                    "proposed_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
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
            ],
        ),
        migrations.CreateModel(
            name="IncidentChange",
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
                        choices=[
                            ("create", "Create"),
                            ("update", "Update"),
                            ("resolve", "Resolve"),
                            ("cancel", "Cancel"),
                        ],
                        max_length=10,
                    ),
                ),
                ("expected_revision", models.PositiveIntegerField(null=True)),
                (
                    "kind",
                    models.CharField(
                        blank=True,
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
                ("title", models.CharField(blank=True, max_length=200)),
                ("notes", models.CharField(blank=True, max_length=2000)),
                ("starts_at", models.DateTimeField(null=True)),
                ("ends_at", models.DateTimeField(null=True)),
                ("expected_return_on", models.DateField(null=True)),
                (
                    "effect",
                    models.CharField(
                        blank=True,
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
                (
                    "applied_revision",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="incidents.incidentrevision",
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
                (
                    "request",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="incident_change",
                        to="change_requests.changerequest",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ProductionChangeItem",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
                (
                    "action",
                    models.CharField(choices=[("set", "Set"), ("revert", "Revert")], max_length=10),
                ),
                ("energy_mwh", models.DecimalField(decimal_places=6, max_digits=15)),
                (
                    "quality",
                    models.CharField(
                        choices=[
                            ("valid", "Valid"),
                            ("outage", "Outage"),
                            ("curtailed", "Curtailed"),
                            ("invalid", "Invalid"),
                        ],
                        max_length=20,
                    ),
                ),
                ("source", models.CharField(max_length=200)),
                (
                    "baseline_energy_mwh",
                    models.DecimalField(decimal_places=6, max_digits=15, null=True),
                ),
                (
                    "baseline_source_kind",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("manual", "Manual"),
                            ("realtime_generation", "Real-time generation"),
                            ("settlement_injection", "Settlement injection"),
                        ],
                        max_length=40,
                    ),
                ),
                (
                    "applied_observation",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.productionobservation",
                    ),
                ),
                (
                    "expected_head",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.productionobservation",
                    ),
                ),
                (
                    "request",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="production_items",
                        to="change_requests.changerequest",
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="changerequest",
            index=models.Index(
                fields=["plant", "status", "created_at"], name="changerequest_plant_status_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="changerequest",
            constraint=models.UniqueConstraint(
                fields=("proposer_membership_id", "idempotency_key"),
                name="changerequest_idempotency_key_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="changerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["production", "incident"])),
                name="changerequest_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="changerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", ["pending", "approved", "rejected", "withdrawn"])
                ),
                name="changerequest_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="changerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("closed_at__isnull", True),
                        ("decision_reason", ""),
                        ("outcome_seen_at__isnull", True),
                        ("reviewed_by__isnull", True),
                        ("status", "pending"),
                    ),
                    models.Q(
                        ("closed_at__isnull", False),
                        ("outcome_seen_at__isnull", True),
                        ("reviewed_by__isnull", True),
                        ("status", "withdrawn"),
                    ),
                    models.Q(
                        ("closed_at__isnull", False),
                        ("reviewed_by__isnull", False),
                        ("status__in", ("approved", "rejected")),
                    ),
                    _connector="OR",
                ),
                name="changerequest_review_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="changerequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("status", "rejected"), _negated=True),
                    models.Q(("decision_reason", ""), _negated=True),
                    _connector="OR",
                ),
                name="changerequest_decision_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("action", "create"),
                        ("expected_revision__isnull", True),
                        ("incident__isnull", True),
                    ),
                    models.Q(
                        ("action__in", ("update", "resolve", "cancel")),
                        ("expected_revision__gte", 1),
                        ("expected_revision__isnull", False),
                        ("incident__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_target_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("action__in", ("resolve", "cancel")),
                    models.Q(
                        ("action__in", ("create", "update")),
                        (
                            "kind__in",
                            [
                                "inverter",
                                "panels",
                                "maintenance",
                                "grid",
                                "price",
                                "other",
                                "multiple",
                            ],
                        ),
                        ("starts_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_values_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("action", "resolve"), _negated=True),
                    ("ends_at__isnull", False),
                    _connector="OR",
                ),
                name="incidentchange_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("starts_at__isnull", True),
                    ("ends_at__isnull", True),
                    ("ends_at__gt", models.F("starts_at")),
                    _connector="OR",
                ),
                name="incidentchange_ends_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(("action__in", ["create", "update", "resolve", "cancel"])),
                name="incidentchange_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "",
                            "inverter",
                            "panels",
                            "maintenance",
                            "grid",
                            "price",
                            "other",
                            "multiple",
                        ],
                    )
                ),
                name="incidentchange_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "effect__in",
                        ["", "plant_stopped", "stations_out", "reduced_capacity", "unknown"],
                    )
                ),
                name="incidentchange_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("action__in", ("resolve", "cancel")),
                        ("available_dc_mw__isnull", True),
                        ("effect", ""),
                        ("stations_out", []),
                    ),
                    models.Q(
                        ("action__in", ("create", "update")),
                        models.Q(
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
                    ),
                    _connector="OR",
                ),
                name="incidentchange_effect_shape_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_return_on__isnull", True),
                    models.Q(
                        ("action__in", ("create", "update")),
                        ("effect__in", ("stations_out", "reduced_capacity")),
                        ("ends_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_expected_return_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(("action__in", ["set", "revert"])),
                name="productionchangeitem_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1000000000"))
                ),
                name="productionchangeitem_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("baseline_energy_mwh__isnull", True),
                    models.Q(
                        ("baseline_energy_mwh__gte", 0),
                        ("baseline_energy_mwh__lt", Decimal("1000000000")),
                    ),
                    _connector="OR",
                ),
                name="productionchangeitem_baseline_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(("ends_at__gt", models.F("starts_at"))),
                name="productionchangeitem_ends_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(("quality__in", ["valid", "outage", "curtailed", "invalid"])),
                name="productionchangeitem_quality_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "baseline_source_kind__in",
                        ["", "manual", "realtime_generation", "settlement_injection"],
                    )
                ),
                name="productionchangeitem_baseline_source_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionchangeitem",
            constraint=models.UniqueConstraint(
                fields=("request", "starts_at", "ends_at"),
                name="productionchangeitem_request_starts_at_ends_at_uniq",
            ),
        ),
        migrations.RunSQL(
            [
                """
ALTER TABLE change_requests_changerequest
    ADD CONSTRAINT changerequest_configuration_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
            ]
        ),
    ]
