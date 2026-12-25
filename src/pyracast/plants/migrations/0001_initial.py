import datetime
import uuid
from decimal import Decimal
from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
import django.db.models.expressions
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
import pyracast.plants.models


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("hosted_weather", "0001_initial"),
        ("regions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Plant",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("name", models.CharField(max_length=200)),
                ("parameters_revision", models.PositiveIntegerField(default=1)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("last_background_served_at", models.DateTimeField(null=True)),
                ("next_stop_check_at", models.DateTimeField(blank=True, null=True)),
                ("stops_unjudged_since", models.DateTimeField(blank=True, null=True)),
                ("stop_judgement_due_at", models.DateTimeField(blank=True, null=True)),
                ("stop_evidence_changed_since", models.DateTimeField(blank=True, null=True)),
                ("forecast_interval_minutes", models.SmallIntegerField(db_default=60, default=60)),
                ("forecast_updates_dirty_since", models.DateTimeField(blank=True, null=True)),
                (
                    "forecast_incident_revision_id",
                    models.PositiveBigIntegerField(blank=True, null=True),
                ),
                ("forecast_update_progress", models.JSONField(blank=True, null=True)),
                (
                    "region",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="regions.region"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MethodIssue",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("version", models.CharField(max_length=30)),
                ("slot_at", models.DateTimeField()),
                ("reference_at", models.DateTimeField()),
                ("target_date", models.DateField()),
                ("cutoff_at", models.DateTimeField()),
                ("issued_at", models.DateTimeField()),
                (
                    "mode",
                    models.CharField(choices=[("paid", "Paid"), ("free", "Free")], max_length=4),
                ),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("live", "Live"),
                            ("retrospective", "Retrospective"),
                            ("shadow", "Shadow"),
                        ],
                        default="live",
                        max_length=13,
                    ),
                ),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("issued", "Issued"),
                            ("too_few_members", "Too few members"),
                            ("short_meter_history", "Short meter history"),
                            ("short_analog_history", "Short analog history"),
                            ("missing_hours", "Missing hours"),
                            ("no_configuration", "No configuration"),
                            ("unsupported_mounting", "Unsupported mounting"),
                            ("undeclared_array_direction", "Array direction not declared"),
                            ("unsupported_export_limit", "Unsupported export limit"),
                            ("missing_inverter_capacity", "Inverter capacity not known"),
                            ("unsupported_site_equipment", "Unsupported site equipment"),
                            ("facts_incomplete", "Incomplete plant facts"),
                            ("method_error", "Method error"),
                            ("attempts_exhausted", "Attempts exhausted"),
                        ],
                        max_length=30,
                    ),
                ),
                ("payloads", models.JSONField(null=True)),
                ("outage_scenarios", models.JSONField(null=True)),
                ("steps", models.JSONField(null=True)),
                (
                    "stages",
                    models.JSONField(
                        db_comment="Hourly mean MW at each step of an issued day. Null when unrecorded.",  # noqa: E501
                        null=True,
                    ),
                ),
                ("inputs", models.JSONField(default=dict)),
                ("diagnostics", models.JSONField(default=dict)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantCapacity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "origin",
                    models.CharField(
                        choices=[
                            ("workspace", "Workspace"),
                            ("platform", "Platform"),
                            ("system", "System"),
                        ],
                        max_length=9,
                    ),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="capacity_revisions",
                        to="plants.plant",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MethodIssueVersion",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("version_number", models.PositiveIntegerField()),
                ("call_fingerprint", models.CharField(max_length=64)),
                ("day_fingerprint", models.CharField(max_length=64)),
                ("incident_revision_ids", models.JSONField(default=list)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("outage_record", "Outage record"),
                            ("capacity_record", "Capacity record"),
                        ],
                        max_length=20,
                    ),
                ),
                ("calculated_at", models.DateTimeField()),
                ("committed_at", models.DateTimeField()),
                ("inputs", models.JSONField(default=dict)),
                ("diagnostics", models.JSONField(default=dict)),
                ("payloads", models.JSONField()),
                ("steps", models.JSONField()),
                ("stages", models.JSONField(null=True)),
                (
                    "issue",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="versions",
                        to="plants.methodissue",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="method_issue_versions",
                        to="plants.plant",
                    ),
                ),
                (
                    "capacity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="methodissue",
            name="capacity",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.CreateModel(
            name="PlantCapacityRow",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("entry", models.PositiveIntegerField()),
                ("first_day", models.DateField()),
                ("export_limit_mw", models.FloatField(null=True)),
                ("dc_capacity_mw", models.FloatField()),
                ("inverter_station_count", models.PositiveSmallIntegerField(null=True)),
                ("inverter_capacity_mw", models.FloatField(null=True)),
                ("storage_present", models.BooleanField(null=True)),
                ("storage_power_mw", models.FloatField(null=True)),
                ("storage_energy_mwh", models.FloatField(null=True)),
                (
                    "storage_coupling",
                    models.CharField(
                        choices=[("ac", "AC-coupled"), ("dc", "DC-coupled")],
                        max_length=10,
                        null=True,
                    ),
                ),
                ("storage_charges_from_grid", models.BooleanField(null=True)),
                ("storage_in_licence", models.BooleanField(null=True)),
                ("storage_in_market_unit", models.BooleanField(null=True)),
                ("other_generation_present", models.BooleanField(null=True)),
                ("other_generation_kind", models.CharField(blank=True, default="", max_length=120)),
                ("other_generation_power_mw", models.FloatField(null=True)),
                ("other_generation_in_licence", models.BooleanField(null=True)),
                ("other_generation_in_market_unit", models.BooleanField(null=True)),
                ("provenance", models.JSONField(default=dict)),
                (
                    "capacity",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rows",
                        to="plants.plantcapacity",
                    ),
                ),
            ],
            options={
                "ordering": ("first_day",),
            },
        ),
        migrations.CreateModel(
            name="PlantCapacityArray",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("position", models.PositiveSmallIntegerField()),
                ("dc_share", models.DecimalField(decimal_places=6, max_digits=7)),
                (
                    "placement",
                    models.CharField(
                        choices=[("ground", "Ground"), ("roof", "Roof")], max_length=10
                    ),
                ),
                (
                    "mount",
                    models.CharField(
                        choices=[
                            ("fixed", "Fixed"),
                            ("single_axis", "Single-axis tracker"),
                            ("dual_axis", "Dual-axis tracker"),
                            ("other", "Other"),
                        ],
                        max_length=20,
                    ),
                ),
                ("tilt", models.FloatField(null=True)),
                ("azimuth", models.FloatField(null=True)),
                ("axis_azimuth", models.FloatField(null=True)),
                ("gcr", models.FloatField(null=True)),
                ("max_angle", models.FloatField(null=True)),
                ("backtrack", models.BooleanField(null=True)),
                ("other_description", models.CharField(blank=True, default="", max_length=300)),
                ("bifacial", models.BooleanField(null=True)),
                ("bifaciality", models.FloatField(null=True)),
                ("gamma_pdc", models.FloatField(null=True)),
                (
                    "thermal_class",
                    models.CharField(
                        choices=[
                            ("freestanding", "Freestanding"),
                            ("semi_integrated", "Semi-integrated"),
                            ("insulated", "Insulated"),
                        ],
                        max_length=20,
                        null=True,
                    ),
                ),
                ("provenance", models.JSONField(default=dict)),
                (
                    "row",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="arrays",
                        to="plants.plantcapacityrow",
                    ),
                ),
            ],
            options={
                "ordering": ("position",),
            },
        ),
        migrations.CreateModel(
            name="PlantCapacityStation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("number", models.PositiveSmallIntegerField()),
                ("name", models.CharField(blank=True, default="", max_length=120)),
                ("ac_capacity_mw", models.FloatField(null=True)),
                ("inverter_make", models.CharField(blank=True, default="", max_length=120)),
                ("provenance", models.JSONField(default=dict)),
                (
                    "row",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="stations",
                        to="plants.plantcapacityrow",
                    ),
                ),
            ],
            options={
                "ordering": ("number",),
            },
        ),
        migrations.CreateModel(
            name="PlantConfiguration",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "revision",
                    models.PositiveIntegerField(verbose_name="Technical details revision"),
                ),
                ("region_revision", models.PositiveIntegerField(verbose_name="Location revision")),
                ("latitude", models.FloatField(verbose_name="Latitude")),
                ("longitude", models.FloatField(verbose_name="Longitude")),
                ("timezone", models.CharField(max_length=100, verbose_name="Time zone")),
                ("production_start", models.DateField(verbose_name="Production start date")),
                ("eic", models.CharField(blank=True, max_length=16, verbose_name="EIC code")),
                ("code_run", models.PositiveIntegerField(default=0)),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        default="net_export",
                        max_length=20,
                        verbose_name="Meter point",
                    ),
                ),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="configurations",
                        to="plants.plant",
                    ),
                ),
                (
                    "region",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="regions.region"
                    ),
                ),
            ],
            options={
                "verbose_name": "technical details",
                "verbose_name_plural": "technical details",
            },
        ),
        migrations.AddField(
            model_name="plant",
            name="current_configuration",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.plantconfiguration",
            ),
        ),
        migrations.AddField(
            model_name="methodissue",
            name="configuration",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="plants.plantconfiguration",
            ),
        ),
        migrations.CreateModel(
            name="PlantEvent",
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
                            ("capacity_changed", "Capacity changed"),
                            ("submission_saved", "Submission saved"),
                            ("configuration_created", "Technical details revision created"),
                            ("plant_renamed", "Plant renamed"),
                            ("observations_imported", "Observations imported"),
                            ("production_imported", "Production imported"),
                            ("production_changed", "Production changed"),
                            ("epias_connected", "EPIAS connected"),
                            ("epias_disconnected", "EPIAS disconnected"),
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
                            ("forecast_interval_changed", "Forecast interval changed"),
                        ],
                        max_length=50,
                    ),
                ),
                ("details", models.JSONField(default=dict)),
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
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantMethodFacts",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("effective_from", models.DateTimeField(null=True)),
                ("revision", models.PositiveIntegerField()),
                ("altitude_m", models.FloatField()),
                ("latitude", models.FloatField()),
                ("longitude", models.FloatField()),
                ("history_from", models.DateField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "origin",
                    models.CharField(
                        choices=[("person", "Person"), ("system", "System")],
                        db_default="person",
                        default="person",
                        max_length=6,
                    ),
                ),
                ("reason", models.TextField(blank=True, default="")),
                (
                    "actor",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "reassessed_for_withdrawal",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="reassessed_facts",
                        to="hosted_weather.hostedrunwithdrawal",
                    ),
                ),
                (
                    "site_location_change",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="method_facts",
                        to="regions.regionlocationchangerequest",
                    ),
                ),
                (
                    "source_run",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosted_weather.hostedrun",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantFactsValidity",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("confirmed_at", models.DateTimeField()),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "source_run",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="hosted_weather.hostedrun"
                    ),
                ),
                (
                    "withdrawal",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="hosted_weather.hostedrunwithdrawal",
                    ),
                ),
                (
                    "facts",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="validities",
                        to="plants.plantmethodfacts",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="methodissue",
            name="facts",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantmethodfacts"
            ),
        ),
        migrations.CreateModel(
            name="PlantProductionPlan",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("target_date", models.DateField()),
                ("decision_at", models.DateTimeField()),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        max_length=16,
                    ),
                ),
                ("source", models.CharField(choices=[("company", "Company plan")], max_length=16)),
                ("source_version", models.CharField(max_length=120)),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "recorded_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantProductionPlanHour",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("energy_mwh", models.DecimalField(decimal_places=6, max_digits=15)),
                (
                    "shortfall_cost_per_mwh",
                    models.DecimalField(decimal_places=6, max_digits=15, null=True),
                ),
                (
                    "surplus_cost_per_mwh",
                    models.DecimalField(decimal_places=6, max_digits=15, null=True),
                ),
                ("currency", models.CharField(max_length=3, null=True)),
                ("cost_recorded_at", models.DateTimeField(null=True)),
                (
                    "cost_recorded_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plan",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plantproductionplan"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantRegime",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("recorded_at", models.DateTimeField()),
                (
                    "origin",
                    models.CharField(
                        choices=[("workspace", "Workspace"), ("platform", "Platform")], max_length=9
                    ),
                ),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="regime_revisions",
                        to="plants.plant",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantRegimeEvidence",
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
                            ("epdk_licence", "EPDK generation licence"),
                            ("call_letter_or_connection", "Call letter or connection agreement"),
                            ("system_usage_agreement", "System usage agreement"),
                            ("epias_record", "EPİAŞ registration record"),
                            ("other", "Other"),
                        ],
                        max_length=32,
                    ),
                ),
                ("reference", models.CharField(max_length=120)),
                ("note", models.CharField(blank=True, default="", max_length=500)),
                ("checked_at", models.DateTimeField()),
                (
                    "checked_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="regime_evidence",
                        to="plants.plant",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantRegimeRow",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("entry", models.PositiveIntegerField()),
                ("first_day", models.DateField()),
                (
                    "licence_kind",
                    models.CharField(
                        choices=[("licensed", "Licensed"), ("unlicensed", "Unlicensed")],
                        max_length=12,
                    ),
                ),
                ("licence_power_mwe", models.FloatField(null=True)),
                ("connection_power_mw", models.FloatField(null=True)),
                (
                    "seller",
                    models.CharField(
                        choices=[
                            ("self", "The plant's own company"),
                            ("incumbent_supplier", "Incumbent supplier"),
                            ("aggregator", "Aggregator"),
                            ("none", "Nobody — all used on site"),
                            ("other", "Other"),
                        ],
                        max_length=20,
                    ),
                ),
                ("seller_other", models.CharField(max_length=200, null=True)),
                (
                    "scheme",
                    models.CharField(
                        choices=[
                            ("market", "Market"),
                            ("yekdem", "YEKDEM"),
                            ("yeka", "YEKA"),
                            ("unlicensed_purchase", "Unlicensed surplus purchase"),
                            ("other", "Other"),
                        ],
                        max_length=24,
                        null=True,
                    ),
                ),
                ("scheme_ends_on", models.DateField(null=True)),
                ("purchase_start", models.DateField(null=True)),
                (
                    "grid_level",
                    models.CharField(
                        choices=[
                            ("transmission", "Transmission"),
                            ("distribution", "Distribution"),
                        ],
                        max_length=16,
                        null=True,
                    ),
                ),
                ("feeds_consumer_at_connection_point", models.BooleanField(null=True)),
                ("field_sources", models.JSONField(default=dict)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "regime",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="rows",
                        to="plants.plantregime",
                    ),
                ),
            ],
            options={
                "ordering": ("first_day",),
            },
        ),
        migrations.CreateModel(
            name="PlantSubmission",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "measurement_basis",
                    models.CharField(
                        choices=[
                            ("net_export", "Energy delivered to the grid"),
                            ("ac_generation", "Inverter output"),
                        ],
                        default="net_export",
                        max_length=20,
                    ),
                ),
                ("production_start", models.DateField(verbose_name="Production start date")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                (
                    "base_configuration",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "plant",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="submission",
                        to="plants.plant",
                    ),
                ),
                (
                    "submitted_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ProductionImport",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("import_key", models.UUIDField()),
                ("file_sha256", models.CharField(max_length=64)),
                ("file_name", models.CharField(max_length=255)),
                (
                    "unit",
                    models.CharField(
                        choices=[("MWh", "MWh"), ("kWh", "kWh"), ("kW", "kW"), ("MW", "MW")],
                        max_length=8,
                    ),
                ),
                ("interval_minutes", models.PositiveSmallIntegerField(blank=True, null=True)),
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
                ("created_at", models.DateTimeField(auto_now_add=True)),
                (
                    "imported_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="production_imports",
                        to="plants.plant",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="PlantSensorReading",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "quantity",
                    models.CharField(
                        choices=[("light", "Light"), ("panel_temperature", "Panel Temperature")],
                        max_length=20,
                    ),
                ),
                (
                    "plane",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("panel", "Panel"),
                            ("horizontal", "Horizontal"),
                            ("unknown", "Unknown"),
                        ],
                        default="",
                        max_length=10,
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("interval_minutes", models.PositiveSmallIntegerField()),
                ("value", models.FloatField(db_comment="Light in W/m²; panel temperature in °C.")),
                (
                    "mark",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("impossible", "Impossible"),
                            ("frozen", "Frozen"),
                            ("night_offset", "Night Offset"),
                            ("jump", "Jump"),
                        ],
                        default="",
                        max_length=12,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="plants.plant",
                    ),
                ),
                (
                    "production_import",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="sensor_readings",
                        to="plants.productionimport",
                    ),
                ),
            ],
        ),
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
                ("sensors_only", models.BooleanField(db_default=False, default=False)),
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
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "configuration",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="plants.plantconfiguration",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
                (
                    "production_import",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="jobs",
                        to="plants.productionimport",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="ProductionObservation",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("code_run", models.PositiveIntegerField(default=0)),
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
                ("starts_at", models.DateTimeField()),
                ("ends_at", models.DateTimeField()),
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
                        default="valid",
                        max_length=20,
                    ),
                ),
                ("source", models.CharField(max_length=200)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("is_current", models.BooleanField(default=True)),
                ("is_reverted", models.BooleanField(default=False)),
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
                    "production_import",
                    models.ForeignKey(
                        blank=True,
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="observations",
                        to="plants.productionimport",
                    ),
                ),
                (
                    "recorded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "supersedes",
                    models.OneToOneField(
                        null=True,
                        on_delete=django.db.models.deletion.RESTRICT,
                        related_name="replacement",
                        to="plants.productionobservation",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="WithdrawalIssueImpact",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("recorded_issue_id", models.BigIntegerField()),
                (
                    "issue_origin",
                    models.CharField(
                        choices=[
                            ("live", "Live"),
                            ("retrospective", "Retrospective"),
                            ("shadow", "Shadow"),
                        ],
                        max_length=13,
                    ),
                ),
                ("target_date", models.DateField()),
                ("slot_at", models.DateTimeField()),
                (
                    "mail_status",
                    models.CharField(
                        choices=[("sent", "Sent"), ("pending", "Pending"), ("none", "None")],
                        max_length=8,
                    ),
                ),
                (
                    "usage_kind",
                    models.CharField(
                        choices=[
                            ("target_weather", "Target"),
                            ("history_weather", "History"),
                            ("facts_source", "Facts"),
                            ("multiple", "Multiple"),
                        ],
                        max_length=16,
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="withdrawal_impacts",
                        to="plants.plant",
                    ),
                ),
                (
                    "withdrawal",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="issue_impacts",
                        to="hosted_weather.hostedrunwithdrawal",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MethodIssueRefusal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("call_fingerprint", models.CharField(max_length=64)),
                ("day_fingerprint", models.CharField(max_length=64)),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("history_start_changed", "History start changed"),
                            ("layout_incompatible", "Layout incompatible"),
                            ("weather_withdrawn", "Weather withdrawn"),
                            ("weather_missing", "Weather missing"),
                            ("inputs_mismatched", "Inputs mismatched"),
                            ("insufficient_history", "Insufficient history"),
                            ("method_error", "Method error"),
                        ],
                        max_length=32,
                    ),
                ),
                ("detail", models.CharField(blank=True, default="", max_length=200)),
                ("recorded_at", models.DateTimeField()),
                (
                    "issue",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="refusals",
                        to="plants.methodissue",
                    ),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="method_issue_refusals",
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(fields=["plant", "-id"], name="methodissuerefusal_obs_idx"),
                    models.Index(
                        fields=["plant", "issue", "-recorded_at"],
                        name="methodissuerefusal_latest_idx",
                    ),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("issue", "call_fingerprint", "day_fingerprint"),
                        name="methodissuerefusal_issue_call_day_fp_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("call_fingerprint__regex", "^[0-9a-f]{64}$")),
                        name="methodissuerefusal_call_fp_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("day_fingerprint__regex", "^[0-9a-f]{64}$")),
                        name="methodissuerefusal_day_fp_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "reason__in",
                                [
                                    "history_start_changed",
                                    "layout_incompatible",
                                    "weather_withdrawn",
                                    "weather_missing",
                                    "inputs_mismatched",
                                    "insufficient_history",
                                    "method_error",
                                ],
                            )
                        ),
                        name="methodissuerefusal_reason_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ForecastUpdateState",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("reference_at", models.DateTimeField()),
                ("slot_at", models.DateTimeField()),
                (
                    "call_scope",
                    models.CharField(
                        choices=[("today", "Today"), ("ahead", "Ahead")], max_length=10
                    ),
                ),
                (
                    "lane",
                    models.CharField(
                        choices=[("forward", "Forward"), ("background", "Background")],
                        max_length=16,
                    ),
                ),
                ("priority_band", models.PositiveSmallIntegerField()),
                ("focus_date", models.DateField()),
                ("directly_covered", models.BooleanField(default=True)),
                ("automatic_candidate", models.BooleanField(default=True)),
                ("target_call_fingerprint", models.CharField(max_length=64)),
                ("target_issues", models.JSONField(default=list)),
                ("due_since", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("retry", "Retry"),
                            ("refused", "Refused"),
                            ("failed", "Failed"),
                        ],
                        default="pending",
                        max_length=16,
                    ),
                ),
                ("available_at", models.DateTimeField()),
                ("dispatched_at", models.DateTimeField(blank=True, null=True)),
                ("lease_token", models.UUIDField(blank=True, null=True)),
                ("lease_expires_at", models.DateTimeField(blank=True, null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("last_error", models.CharField(blank=True, default="", max_length=200)),
                ("settled_at", models.DateTimeField(blank=True, null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="forecast_update_states",
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(
                        fields=[
                            "lane",
                            "status",
                            "priority_band",
                            "-directly_covered",
                            "-focus_date",
                            "due_since",
                            "id",
                        ],
                        name="forecastupdatestate_due_idx",
                    ),
                    models.Index(fields=["plant", "status"], name="forecastupdatestate_ps_idx"),
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "reference_at", "slot_at", "call_scope"),
                        name="forecastupdatestate_call_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("call_scope__in", ["today", "ahead"])),
                        name="forecastupdatestate_call_scope_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("lane__in", ["forward", "background"])),
                        name="forecastupdatestate_lane_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("status__in", ["pending", "running", "retry", "refused", "failed"])
                        ),
                        name="forecastupdatestate_status_chk",
                    ),
                    models.CheckConstraint(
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
                        name="forecastupdatestate_lease_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("priority_band__lte", 2)),
                        name="forecastupdatestate_priority_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("reference_at__lte", models.F("slot_at"))),
                        name="forecastupdatestate_reference_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("target_call_fingerprint__regex", "^[0-9a-f]{64}$")),
                        name="forecastupdatestate_call_fp_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("settled_at__isnull", False), ("status__in", ("refused", "failed"))
                            ),
                            models.Q(
                                ("settled_at__isnull", True),
                                ("status__in", ("pending", "running", "retry")),
                            ),
                            _connector="OR",
                        ),
                        name="forecastupdatestate_settled_chk",
                    ),
                ],
            },
        ),
        migrations.AddConstraint(
            model_name="plantcapacity",
            constraint=models.UniqueConstraint(
                fields=("plant", "revision"), name="plantcapacity_revision_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacity",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantcapacity_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacity",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gt", 0)), name="plantcapacity_revision_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacity",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["workspace", "platform", "system"])),
                name="plantcapacity_origin_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="methodissueversion",
            index=models.Index(fields=["plant", "-id"], name="methodissueversion_obs_idx"),
        ),
        migrations.AddIndex(
            model_name="methodissueversion",
            index=models.Index(
                fields=["plant", "issue", "-version_number"], name="methodissueversion_latest_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.UniqueConstraint(
                fields=("issue", "version_number"), name="methodissueversion_issue_version_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("version_number__gte", 1)),
                name="methodissueversion_version_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("committed_at__gte", models.F("calculated_at"))),
                name="methodissueversion_committed_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("call_fingerprint__regex", "^[0-9a-f]{64}$")),
                name="methodissueversion_call_fp_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("day_fingerprint__regex", "^[0-9a-f]{64}$")),
                name="methodissueversion_day_fp_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(
                        pyracast.db.JsonType("incident_revision_ids"), "array"
                    )
                ),
                name="methodissueversion_incidents_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("payloads"), "object")
                ),
                name="methodissueversion_payloads_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("steps"), "array")
                ),
                name="methodissueversion_steps_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("stages__isnull", True),
                    django.db.models.lookups.Exact(pyracast.db.JsonType("stages"), "object"),
                    _connector="OR",
                ),
                name="methodissueversion_stages_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissueversion",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__in", ["outage_record", "capacity_record"])),
                name="methodissueversion_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.UniqueConstraint(
                fields=("capacity", "entry"), name="plantcapacityrow_entry_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.UniqueConstraint(
                fields=("capacity", "first_day"), name="plantcapacityrow_day_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry__gt", 0)), name="plantcapacityrow_entry_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(("dc_capacity_mw__gt", 0), ("dc_capacity_mw__lt", float("inf"))),
                name="plantcapacityrow_dc_capacity_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("export_limit_mw__isnull", True),
                    models.Q(("export_limit_mw__gte", 0), ("export_limit_mw__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantcapacityrow_export_limit_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("inverter_station_count__isnull", True),
                    models.Q(
                        ("inverter_station_count__gte", 1), ("inverter_station_count__lte", 100)
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_inverter_station_count_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("inverter_capacity_mw__isnull", True),
                    models.Q(
                        ("inverter_capacity_mw__gt", 0), ("inverter_capacity_mw__lt", float("inf"))
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_inverter_capacity_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("storage_power_mw__isnull", True),
                    models.Q(("storage_power_mw__gt", 0), ("storage_power_mw__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantcapacityrow_storage_power_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("storage_energy_mwh__isnull", True),
                    models.Q(
                        ("storage_energy_mwh__gt", 0), ("storage_energy_mwh__lt", float("inf"))
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_storage_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(("storage_coupling__in", ["ac", "dc"])),
                name="plantcapacityrow_storage_coupling_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("storage_present", True), ("storage_present__isnull", False)),
                    models.Q(
                        ("storage_charges_from_grid__isnull", True),
                        ("storage_coupling__isnull", True),
                        ("storage_energy_mwh__isnull", True),
                        ("storage_in_licence__isnull", True),
                        ("storage_in_market_unit__isnull", True),
                        ("storage_power_mw__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_storage_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("other_generation_power_mw__isnull", True),
                    models.Q(
                        ("other_generation_power_mw__gt", 0),
                        ("other_generation_power_mw__lt", float("inf")),
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_other_generation_power_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("other_generation_present", True),
                        ("other_generation_present__isnull", False),
                    ),
                    models.Q(
                        ("other_generation_in_licence__isnull", True),
                        ("other_generation_in_market_unit__isnull", True),
                        ("other_generation_kind", ""),
                        ("other_generation_power_mw__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantcapacityrow_other_generation_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("provenance"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "provenance",
                            models.Value(
                                'strict $.keyvalue() ? (!(@.key == "dc_capacity_mw" || @.key == "export_limit_mw" || @.key == "inverter_capacity_mw" || @.key == "inverter_station_count" || @.key == "storage_present" || @.key == "storage_power_mw" || @.key == "storage_energy_mwh" || @.key == "storage_coupling" || @.key == "storage_charges_from_grid" || @.key == "storage_in_licence" || @.key == "storage_in_market_unit" || @.key == "other_generation_present" || @.key == "other_generation_kind" || @.key == "other_generation_power_mw" || @.key == "other_generation_in_licence" || @.key == "other_generation_in_market_unit") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'  # noqa: E501
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="plantcapacityrow_provenance_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.UniqueConstraint(
                fields=("row", "position"), name="plantcapacityarray_position_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(("position__gte", 1)), name="plantcapacityarray_position_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(("dc_share__gt", Decimal("0")), ("dc_share__lte", Decimal("1"))),
                name="plantcapacityarray_dc_share_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(("placement__in", ["ground", "roof"])),
                name="plantcapacityarray_placement_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(("mount__in", ["fixed", "single_axis", "dual_axis", "other"])),
                name="plantcapacityarray_mount_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("thermal_class__in", ["freestanding", "semi_integrated", "insulated"])
                ),
                name="plantcapacityarray_thermal_class_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("axis_azimuth__isnull", True),
                        ("azimuth__gte", 0),
                        ("azimuth__isnull", False),
                        ("azimuth__lt", 360),
                        ("backtrack__isnull", True),
                        ("gcr__isnull", True),
                        ("max_angle__isnull", True),
                        ("mount", "fixed"),
                        ("other_description", ""),
                        ("tilt__gte", 0),
                        ("tilt__isnull", False),
                        ("tilt__lte", 90),
                    ),
                    models.Q(
                        ("axis_azimuth__gte", 0),
                        ("axis_azimuth__isnull", False),
                        ("axis_azimuth__lt", 360),
                        ("azimuth__isnull", True),
                        ("backtrack__isnull", False),
                        ("gcr__gt", 0),
                        ("gcr__isnull", False),
                        ("gcr__lte", 1),
                        ("max_angle__gt", 0),
                        ("max_angle__isnull", False),
                        ("max_angle__lte", 90),
                        ("mount", "single_axis"),
                        ("other_description", ""),
                        ("tilt__isnull", True),
                    ),
                    models.Q(
                        ("axis_azimuth__isnull", True),
                        ("azimuth__isnull", True),
                        ("backtrack__isnull", True),
                        ("gcr__isnull", True),
                        ("max_angle__isnull", True),
                        ("mount", "dual_axis"),
                        ("other_description", ""),
                        ("tilt__isnull", True),
                    ),
                    models.Q(
                        ("axis_azimuth__isnull", True),
                        ("azimuth__isnull", True),
                        ("backtrack__isnull", True),
                        ("gcr__isnull", True),
                        ("max_angle__isnull", True),
                        ("mount", "other"),
                        ("tilt__isnull", True),
                        models.Q(("other_description__regex", "^\\s*$"), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="plantcapacityarray_mount_fields_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("bifaciality__isnull", True),
                    models.Q(
                        ("bifacial", True),
                        ("bifacial__isnull", False),
                        ("bifaciality__gt", 0),
                        ("bifaciality__lte", 1),
                    ),
                    _connector="OR",
                ),
                name="plantcapacityarray_bifaciality_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("gamma_pdc__isnull", True),
                    models.Q(("gamma_pdc__gte", -0.01), ("gamma_pdc__lt", 0)),
                    _connector="OR",
                ),
                name="plantcapacityarray_gamma_pdc_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityarray",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("provenance"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "provenance",
                            models.Value(
                                'strict $.keyvalue() ? (!(@.key == "dc_share" || @.key == "placement" || @.key == "mount" || @.key == "tilt" || @.key == "azimuth" || @.key == "axis_azimuth" || @.key == "gcr" || @.key == "max_angle" || @.key == "backtrack" || @.key == "other_description" || @.key == "bifacial" || @.key == "bifaciality" || @.key == "gamma_pdc" || @.key == "thermal_class") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'  # noqa: E501
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="plantcapacityarray_provenance_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacitystation",
            constraint=models.UniqueConstraint(
                fields=("row", "number"), name="plantcapacitystation_number_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacitystation",
            constraint=models.CheckConstraint(
                condition=models.Q(("number__gte", 1), ("number__lte", 100)),
                name="plantcapacitystation_number_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacitystation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ac_capacity_mw__isnull", True),
                    models.Q(("ac_capacity_mw__gt", 0), ("ac_capacity_mw__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantcapacitystation_ac_capacity_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcapacitystation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("provenance"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "provenance",
                            models.Value(
                                'strict $.keyvalue() ? (!(@.key == "name" || @.key == "ac_capacity_mw" || @.key == "inverter_make") || @.value.type() != "string" || (@.value != "assumed" && @.value != "derived"))'  # noqa: E501
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="plantcapacitystation_provenance_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.UniqueConstraint(
                fields=("plant", "revision"), name="plantconfiguration_plant_revision_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantconfiguration_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gte", 1)), name="plantconfiguration_revision_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(("latitude__gte", -90), ("latitude__lte", 90)),
                name="plantconfiguration_latitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(("longitude__gte", -180), ("longitude__lte", 180)),
                name="plantconfiguration_longitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="plantconfiguration_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("code_run", 0), models.Q(("eic", ""), _negated=True), _connector="OR"
                ),
                name="plantconfiguration_code_run_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="plant",
            index=models.Index(
                condition=models.Q(("forecast_updates_dirty_since__isnull", False)),
                fields=["forecast_updates_dirty_since"],
                name="plant_update_dirty_idx",
            ),
        ),
        migrations.AddIndex(
            model_name="plant",
            index=models.Index(
                condition=models.Q(("stop_judgement_due_at__isnull", False)),
                fields=["stop_judgement_due_at"],
                name="plant_stop_judgement_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.UniqueConstraint(
                fields=("id", "region"), name="plant_id_region_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.UniqueConstraint(fields=("region",), name="plant_region_uniq"),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.CheckConstraint(
                condition=models.Q(("forecast_interval_minutes__in", (15, 60))),
                name="plant_forecast_interval_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("stop_judgement_due_at__isnull", True),
                        ("stops_unjudged_since__isnull", True),
                    ),
                    models.Q(
                        ("stop_judgement_due_at__isnull", False),
                        ("stops_unjudged_since__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="plant_stop_judgement_chk",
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
                            "forecast_interval_changed",
                        ],
                    )
                ),
                name="plantevent_action_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.UniqueConstraint(
                fields=("plant", "revision"), name="plantmethodfacts_revision_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantmethodfacts_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["person", "system"])),
                name="plantmethodfacts_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("effective_from__isnull", True),
                        ("reassessed_for_withdrawal__isnull", True),
                    ),
                    models.Q(
                        ("effective_from__isnull", False),
                        ("origin", "system"),
                        ("reassessed_for_withdrawal__isnull", False),
                        models.Q(
                            ("source_run", models.F("reassessed_for_withdrawal")), _negated=True
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantmethodfacts_withdrawal_scope_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantmethodfacts",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("actor__isnull", True),
                        ("origin", "system"),
                        ("reason", ""),
                        ("source_run__isnull", False),
                    ),
                    models.Q(
                        ("actor__isnull", False),
                        ("origin", "person"),
                        ("source_run__isnull", True),
                        models.Q(("reason__regex", "^\\s*$"), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="plantmethodfacts_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantfactsvalidity",
            constraint=models.UniqueConstraint(
                fields=("facts", "withdrawal"), name="plantfactsvalidity_facts_withdrawal_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantfactsvalidity",
            constraint=models.CheckConstraint(
                condition=models.Q(("source_run", models.F("withdrawal")), _negated=True),
                name="plantfactsvalidity_distinct_run_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="methodissue",
            index=models.Index(fields=["plant", "-id"], name="methodissue_observed_idx"),
        ),
        migrations.AddIndex(
            model_name="methodissue",
            index=models.Index(fields=["plant", "reference_at"], name="methodissue_reference_idx"),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="methodissue_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("reference_at__lte", models.F("slot_at"))),
                name="methodissue_reference_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin__in", ("live", "retrospective"))),
                fields=("plant", "slot_at", "target_date"),
                name="methodissue_slot_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                condition=models.Q(("origin", "shadow")),
                fields=("plant", "slot_at", "target_date"),
                name="methodissue_shadow_slot_day_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "issued",
                            "too_few_members",
                            "short_meter_history",
                            "short_analog_history",
                            "missing_hours",
                            "no_configuration",
                            "unsupported_mounting",
                            "undeclared_array_direction",
                            "unsupported_export_limit",
                            "missing_inverter_capacity",
                            "unsupported_site_equipment",
                            "facts_incomplete",
                            "method_error",
                            "attempts_exhausted",
                        ],
                    )
                ),
                name="methodissue_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("mode__in", ["paid", "free"])), name="methodissue_mode_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("issued_at__gte", models.F("slot_at"))),
                name="methodissue_issued_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("configuration__isnull", False),
                        ("outage_scenarios__isnull", False),
                        ("payloads__isnull", False),
                        ("status", "issued"),
                        ("steps__isnull", False),
                    ),
                    models.Q(
                        models.Q(("status", "issued"), _negated=True),
                        ("outage_scenarios__isnull", True),
                        ("payloads__isnull", True),
                        ("steps__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="methodissue_payload_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("stages__isnull", True),
                    models.Q(
                        ("status", "issued"),
                        django.db.models.lookups.Exact(pyracast.db.JsonType("stages"), "object"),
                    ),
                    _connector="OR",
                ),
                name="methodissue_stages_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["live", "retrospective", "shadow"])),
                name="methodissue_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("origin__in", ("live", "shadow")),
                    models.Q(("issued_at__gte", models.F("cutoff_at")), ("status", "issued")),
                    _connector="OR",
                ),
                name="methodissue_retrospective_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplan",
            constraint=models.UniqueConstraint(
                fields=("plant", "target_date", "decision_at"),
                name="plantproductionplan_decision_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplan",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="plantproductionplan_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplan",
            constraint=models.CheckConstraint(
                condition=models.Q(("source__in", ["company"])),
                name="plantproductionplan_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplanhour",
            constraint=models.UniqueConstraint(
                fields=("plan", "starts_at"), name="plantproductionplanhour_plan_start_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplanhour",
            constraint=models.CheckConstraint(
                condition=models.Q(("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1E+9"))),
                name="plantproductionplanhour_energy_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantproductionplanhour",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("cost_recorded_at__isnull", True),
                        ("cost_recorded_by__isnull", True),
                        ("currency__isnull", True),
                        ("shortfall_cost_per_mwh__isnull", True),
                        ("surplus_cost_per_mwh__isnull", True),
                    ),
                    models.Q(
                        ("cost_recorded_at__isnull", False),
                        ("currency__isnull", False),
                        ("currency__regex", "^[A-Z]{3}$"),
                        ("shortfall_cost_per_mwh__isnull", False),
                        ("shortfall_cost_per_mwh__lt", Decimal("1E+9")),
                        ("surplus_cost_per_mwh__isnull", False),
                        ("surplus_cost_per_mwh__lt", Decimal("1E+9")),
                    ),
                    _connector="OR",
                ),
                name="plantproductionplanhour_costs_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregime",
            constraint=models.UniqueConstraint(
                fields=("plant", "revision"), name="plantregime_revision_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregime",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantregime_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregime",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gt", 0)), name="plantregime_revision_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregime",
            constraint=models.CheckConstraint(
                condition=models.Q(("origin__in", ["workspace", "platform"])),
                name="plantregime_origin_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="plantregimeevidence",
            index=models.Index(
                fields=["plant", "checked_at"], name="plantregimeevidence_plant_idx"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimeevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "epdk_licence",
                            "call_letter_or_connection",
                            "system_usage_agreement",
                            "epias_record",
                            "other",
                        ],
                    )
                ),
                name="plantregimeevidence_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimeevidence",
            constraint=models.CheckConstraint(
                condition=models.Q(("reference__regex", "^\\s*$"), _negated=True),
                name="plantregimeevidence_reference_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.UniqueConstraint(
                fields=("regime", "entry"), name="plantregimerow_entry_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.UniqueConstraint(
                fields=("regime", "first_day"), name="plantregimerow_day_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(("entry__gt", 0)), name="plantregimerow_entry_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(("licence_kind__in", ["licensed", "unlicensed"])),
                name="plantregimerow_licence_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("seller__in", ["self", "incumbent_supplier", "aggregator", "none", "other"])
                ),
                name="plantregimerow_seller_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("scheme__in", ["market", "yekdem", "yeka", "unlicensed_purchase", "other"])
                ),
                name="plantregimerow_scheme_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(("grid_level__in", ["transmission", "distribution"])),
                name="plantregimerow_grid_level_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_power_mwe__isnull", True),
                    models.Q(("licence_power_mwe__gt", 0), ("licence_power_mwe__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantregimerow_licence_mwe_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("connection_power_mw__isnull", True),
                    models.Q(
                        ("connection_power_mw__gte", 0), ("connection_power_mw__lt", float("inf"))
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_connection_mw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("licence_kind", "licensed"),
                        ("seller__in", ["self", "aggregator", "other"]),
                    ),
                    models.Q(
                        ("licence_kind", "unlicensed"),
                        ("seller__in", ["incumbent_supplier", "aggregator", "none", "other"]),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_seller_licence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("scheme__isnull", True),
                    models.Q(
                        ("licence_kind", "licensed"),
                        ("scheme__in", ["market", "yekdem", "yeka", "other"]),
                    ),
                    models.Q(
                        ("licence_kind", "unlicensed"),
                        ("scheme__in", ["unlicensed_purchase", "other"]),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_scheme_licence_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_kind", "licensed"),
                    ("licence_power_mwe__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_unlicensed_power_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_kind", "unlicensed"),
                    ("purchase_start__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_licensed_dates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("licence_kind", "unlicensed"),
                    ("feeds_consumer_at_connection_point__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_feeds_consumer_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("seller", "other"), ("seller_other__isnull", True), _connector="OR"
                ),
                name="plantregimerow_seller_other_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("scheme__in", ["yekdem", "yeka", "other"]), ("scheme__isnull", False)
                    ),
                    ("scheme_ends_on__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_scheme_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("seller_other__isnull", True),
                    models.Q(("seller_other__regex", "^\\s*$"), _negated=True),
                    _connector="OR",
                ),
                name="plantregimerow_nonblank_text_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    django.db.models.lookups.Exact(pyracast.db.JsonType("field_sources"), "object"),
                    models.Q(
                        pyracast.db.JsonPathExists(
                            "field_sources",
                            models.Value(
                                'strict $.keyvalue() ? (!(@.key == "licence_kind" || @.key == "licence_power_mwe" || @.key == "connection_power_mw" || @.key == "seller" || @.key == "seller_other" || @.key == "scheme" || @.key == "scheme_ends_on" || @.key == "purchase_start" || @.key == "grid_level" || @.key == "feeds_consumer_at_connection_point") || @.value.type() != "string" || (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'  # noqa: E501
                            ),
                        ),
                        _negated=True,
                    ),
                ),
                name="plantregimerow_field_sources_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsubmission",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="plantsubmission_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.UniqueConstraint(
                fields=("id", "plant", "measurement_basis"),
                name="productionimport_id_plant_basis_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="productionimport_id_plant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.UniqueConstraint(
                fields=("plant", "import_key"), name="productionimport_plant_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(("unit__in", ["MWh", "kWh", "kW", "MW"])),
                name="productionimport_unit_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="productionimport_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("interval_minutes__isnull", True),
                    ("interval_minutes__in", (15, 30, 60)),
                    _connector="OR",
                ),
                name="productionimport_interval_minutes_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_sha256__regex", "^[0-9a-f]{64}$")),
                name="productionimport_file_sha256_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimport",
            constraint=models.CheckConstraint(
                condition=models.Q(("file_name__regex", "^\\s*$"), _negated=True),
                name="productionimport_file_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.UniqueConstraint(
                fields=("plant", "quantity", "starts_at"),
                name="plantsensorreading_plant_quantity_start_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.CheckConstraint(
                condition=models.Q(("interval_minutes__in", (15, 30, 60))),
                name="plantsensorreading_interval_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.CheckConstraint(
                condition=models.Q(("quantity__in", ["light", "panel_temperature"])),
                name="plantsensorreading_quantity_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.CheckConstraint(
                condition=models.Q(("plane__in", ["", "panel", "horizontal", "unknown"])),
                name="plantsensorreading_plane_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("mark__in", ["", "impossible", "frozen", "night_offset", "jump"])
                ),
                name="plantsensorreading_mark_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantsensorreading",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("quantity", "light"), models.Q(("plane", ""), _negated=True)),
                    models.Q(("quantity", "panel_temperature"), ("plane", "")),
                    _connector="OR",
                ),
                name="plantsensorreading_light_plane_chk",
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
                    ("configuration__isnull", False),
                    models.Q(("status__in", ("writing", "succeeded")), _negated=True),
                    _connector="OR",
                ),
                name="productionimportjob_conf_chk",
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
                fields=("plant", "import_key"), name="productionimportjob_plant_key_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("is_current", True)),
                fields=("plant", "code_run", "measurement_basis", "starts_at", "ends_at"),
                name="productionobservation_plant_run_basis_interval_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "ends_at",
                        django.db.models.expressions.CombinedExpression(
                            models.F("starts_at"),
                            "+",
                            models.Value(datetime.timedelta(seconds=900)),
                        ),
                    ),
                    (
                        "ends_at",
                        django.db.models.expressions.CombinedExpression(
                            models.F("starts_at"),
                            "+",
                            models.Value(datetime.timedelta(seconds=1800)),
                        ),
                    ),
                    (
                        "ends_at",
                        django.db.models.expressions.CombinedExpression(
                            models.F("starts_at"),
                            "+",
                            models.Value(datetime.timedelta(seconds=3600)),
                        ),
                    ),
                    _connector="OR",
                ),
                name="productionobservation_ends_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("energy_mwh__gte", 0), ("energy_mwh__lt", Decimal("1000000000"))
                ),
                name="productionobservation_energy_mwh_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(("quality__in", ["valid", "outage", "curtailed", "invalid"])),
                name="productionobservation_quality_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(("measurement_basis__in", ["net_export", "ac_generation"])),
                name="productionobservation_measurement_basis_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(("is_current", True), ("is_reverted", False)),
                expressions=(
                    ("plant", "="),
                    ("code_run", "="),
                    ("measurement_basis", "="),
                    (
                        pyracast.plants.models.TsTzRange(
                            "starts_at",
                            "ends_at",
                            django.contrib.postgres.fields.ranges.RangeBoundary(),
                        ),
                        "&&",
                    ),
                ),
                name="productionobservation_plant_interval_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionobservation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("is_reverted", False), ("supersedes__isnull", False), _connector="OR"
                ),
                name="productionobservation_is_reverted_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("issue_origin__in", ["live", "retrospective", "shadow"])),
                name="withdrawalissueimpact_issue_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("mail_status__in", ["sent", "pending", "none"])),
                name="withdrawalissueimpact_mail_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "usage_kind__in",
                        ["target_weather", "history_weather", "facts_source", "multiple"],
                    )
                ),
                name="withdrawalissueimpact_usage_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.CheckConstraint(
                condition=models.Q(("recorded_issue_id__gt", 0)),
                name="withdrawalissueimpact_issue_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="withdrawalissueimpact",
            constraint=models.UniqueConstraint(
                fields=("withdrawal", "recorded_issue_id"),
                name="withdrawalissueimpact_withdrawal_issue_uniq",
            ),
        ),
        migrations.RunSQL(
            [
                """
ALTER TABLE plants_plant
    ADD CONSTRAINT plant_current_configuration_fk
    FOREIGN KEY (current_configuration_id, id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_plantconfiguration
    ADD CONSTRAINT plantconfiguration_plant_region_fk
    FOREIGN KEY (plant_id, region_id)
    REFERENCES plants_plant (id, region_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_productionobservation
    ADD CONSTRAINT productionobservation_configuration_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_methodissue
    ADD CONSTRAINT methodissue_configuration_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_methodissue
    ADD CONSTRAINT methodissue_facts_plant_fk
    FOREIGN KEY (facts_id, plant_id)
    REFERENCES plants_plantmethodfacts (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_methodissue
    ADD CONSTRAINT methodissue_capacity_plant_fk
    FOREIGN KEY (capacity_id, plant_id)
    REFERENCES plants_plantcapacity (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION refuse_plantcapacity_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded capacity lists are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantcapacity_immutable
    BEFORE UPDATE ON plants_plantcapacity
    FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacity_update()
""",
                """
CREATE FUNCTION refuse_plantcapacityrow_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded capacity rows are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantcapacityrow_immutable
    BEFORE UPDATE ON plants_plantcapacityrow
    FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacityrow_update()
""",
                """
CREATE FUNCTION refuse_plantcapacityarray_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded capacity arrays are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantcapacityarray_immutable
    BEFORE UPDATE ON plants_plantcapacityarray
    FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacityarray_update()
""",
                """
CREATE FUNCTION refuse_plantcapacitystation_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded capacity stations are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantcapacitystation_immutable
    BEFORE UPDATE ON plants_plantcapacitystation
    FOR EACH ROW EXECUTE FUNCTION refuse_plantcapacitystation_update()
""",
                """
CREATE FUNCTION check_plantcapacityrow_arrays() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                array_count integer;
                share_sum numeric;
            BEGIN
                SELECT COUNT(*), COALESCE(SUM(dc_share), 0)
                INTO array_count, share_sum
                FROM plants_plantcapacityarray
                WHERE row_id = NEW.id;
                IF array_count < 1 OR share_sum <> 1 THEN
                    RAISE EXCEPTION 'Capacity row arrays must have positive shares summing to 1'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            $$
""",
                """
CREATE CONSTRAINT TRIGGER plantcapacityrow_arrays_chk
    AFTER INSERT ON plants_plantcapacityrow
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_plantcapacityrow_arrays()
""",
                """
CREATE FUNCTION check_plantcapacityarray_shares() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                array_count integer;
                share_sum numeric;
            BEGIN
                SELECT COUNT(*), COALESCE(SUM(dc_share), 0)
                INTO array_count, share_sum
                FROM plants_plantcapacityarray
                WHERE row_id = NEW.row_id;
                IF array_count < 1 OR share_sum <> 1 THEN
                    RAISE EXCEPTION 'Capacity row arrays must have positive shares summing to 1'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            $$
""",
                """
CREATE CONSTRAINT TRIGGER plantcapacityarray_shares_chk
    AFTER INSERT ON plants_plantcapacityarray
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_plantcapacityarray_shares()
""",
                """
CREATE FUNCTION check_plantcapacityrow_stations() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                station_count integer;
                max_number integer;
            BEGIN
                SELECT COUNT(*), COALESCE(MAX(number), 0)
                INTO station_count, max_number
                FROM plants_plantcapacitystation
                WHERE row_id = NEW.id;
                IF (NEW.inverter_station_count IS NULL AND station_count <> 0)
                    OR (
                        NEW.inverter_station_count IS NOT NULL
                        AND (
                            station_count <> NEW.inverter_station_count
                            OR max_number <> NEW.inverter_station_count
                        )
                    ) THEN
                    RAISE EXCEPTION
                        'Capacity row stations must match inverter_station_count numbered 1..N'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            $$
""",
                """
CREATE CONSTRAINT TRIGGER plantcapacityrow_stations_chk
    AFTER INSERT ON plants_plantcapacityrow
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_plantcapacityrow_stations()
""",
                """
CREATE FUNCTION check_plantcapacitystation_count() RETURNS trigger LANGUAGE plpgsql AS $$
            DECLARE
                expected_count smallint;
                station_count integer;
                max_number integer;
            BEGIN
                SELECT inverter_station_count
                INTO expected_count
                FROM plants_plantcapacityrow
                WHERE id = NEW.row_id;
                SELECT COUNT(*), COALESCE(MAX(number), 0)
                INTO station_count, max_number
                FROM plants_plantcapacitystation
                WHERE row_id = NEW.row_id;
                IF (expected_count IS NULL AND station_count <> 0)
                    OR (
                        expected_count IS NOT NULL
                        AND (
                            station_count <> expected_count
                            OR max_number <> expected_count
                        )
                    ) THEN
                    RAISE EXCEPTION
                        'Capacity row stations must match inverter_station_count numbered 1..N'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NULL;
            END;
            $$
""",
                """
CREATE CONSTRAINT TRIGGER plantcapacitystation_count_chk
    AFTER INSERT ON plants_plantcapacitystation
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION check_plantcapacitystation_count()
""",
                """
CREATE FUNCTION guard_method_facts_site() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.site_location_change_id IS NOT NULL AND NOT EXISTS (
                SELECT 1 FROM regions_regionlocationchangerequest c
                JOIN plants_plant p ON p.region_id = c.region_id
                WHERE c.id = NEW.site_location_change_id AND p.id = NEW.plant_id
                  AND c.status = 'approved' AND c.latitude = NEW.latitude
                  AND c.longitude = NEW.longitude
            ) THEN
                RAISE EXCEPTION 'Invalid site for facts' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER plantmethodfacts_site_scope_guard
    BEFORE INSERT ON plants_plantmethodfacts
    FOR EACH ROW EXECUTE FUNCTION guard_method_facts_site()
""",
                """
CREATE FUNCTION refuse_plantfactsvalidity_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Site confirmations are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantfactsvalidity_immutable
    BEFORE UPDATE ON plants_plantfactsvalidity
    FOR EACH ROW EXECUTE FUNCTION refuse_plantfactsvalidity_update()
""",
                """
CREATE FUNCTION refuse_withdrawalissueimpact_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Withdrawal impacts are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER withdrawalissueimpact_immutable
    BEFORE UPDATE ON plants_withdrawalissueimpact
    FOR EACH ROW EXECUTE FUNCTION refuse_withdrawalissueimpact_update()
""",
                """
CREATE FUNCTION guard_facts_validity() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM plants_plantmethodfacts f
                JOIN hosted_weather_hostedrunwithdrawal w ON w.run_id = NEW.withdrawal_id
                JOIN hosted_weather_hostedrunavailability a ON a.run_id = NEW.source_run_id
                WHERE f.id = NEW.facts_id AND f.plant_id = NEW.plant_id AND f.origin = 'system'
                  AND NEW.confirmed_at >= GREATEST(w.withdrawn_at, a.available_at, f.recorded_at)
                  AND NOT EXISTS (
                      SELECT 1 FROM hosted_weather_hostedrunwithdrawal prior
                      WHERE prior.run_id = NEW.source_run_id
                        AND prior.withdrawn_at <= NEW.confirmed_at
                  )
            ) THEN
                RAISE EXCEPTION 'Invalid site confirmation' USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END;
        $$
""",
                """
CREATE TRIGGER plantfactsvalidity_scope_guard
    BEFORE INSERT ON plants_plantfactsvalidity
    FOR EACH ROW EXECUTE FUNCTION guard_facts_validity()
""",
                """
CREATE FUNCTION refuse_plantmethodfacts_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Recorded plant method facts are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantmethodfacts_immutable
    BEFORE UPDATE ON plants_plantmethodfacts
    FOR EACH ROW EXECUTE FUNCTION refuse_plantmethodfacts_update()
""",
                """
CREATE FUNCTION refuse_methodissue_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Stored method issues are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER methodissue_immutable
    BEFORE UPDATE ON plants_methodissue
    FOR EACH ROW EXECUTE FUNCTION refuse_methodissue_update()
""",
                """
ALTER TABLE plants_plantsubmission
    ADD CONSTRAINT plantsubmission_base_configuration_plant_fk
    FOREIGN KEY (base_configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION guard_productionobservation_revision() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    IF NOT (OLD.is_current AND NOT NEW.is_current)
                        OR to_jsonb(NEW) - 'is_current' <> to_jsonb(OLD) - 'is_current' THEN
                        RAISE EXCEPTION 'Production observation revisions are immutable'
                            USING ERRCODE = '23514';
                    END IF;
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.plant_id = NEW.plant_id
                      AND previous.starts_at = NEW.starts_at
                      AND previous.ends_at = NEW.ends_at
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same plant and interval'
                        USING ERRCODE = '23514';
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.code_run = NEW.code_run
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same code run'
                        USING ERRCODE = '23514';
                ELSIF NEW.supersedes_id IS NOT NULL AND NOT EXISTS (
                    SELECT 1
                    FROM plants_productionobservation AS previous
                    WHERE previous.id = NEW.supersedes_id
                      AND previous.measurement_basis = NEW.measurement_basis
                ) THEN
                    RAISE EXCEPTION 'A production revision supersedes the same measurement basis'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER productionobservation_revision_guard
    BEFORE INSERT OR UPDATE ON plants_productionobservation
    FOR EACH ROW EXECUTE FUNCTION guard_productionobservation_revision()
""",
                """
CREATE FUNCTION refuse_productionimport_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Production imports are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER productionimport_immutable
    BEFORE UPDATE ON plants_productionimport
    FOR EACH ROW EXECUTE FUNCTION refuse_productionimport_update()
""",
                """
ALTER TABLE plants_productionobservation
    ADD CONSTRAINT productionobservation_import_plant_basis_fk
    FOREIGN KEY (production_import_id, plant_id, measurement_basis)
    REFERENCES plants_productionimport (id, plant_id, measurement_basis)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_productionimportjob
    ADD CONSTRAINT productionimportjob_config_plant_fk
    FOREIGN KEY (configuration_id, plant_id)
    REFERENCES plants_plantconfiguration (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_productionimportjob
    ADD CONSTRAINT productionimportjob_import_plant_basis_fk
    FOREIGN KEY (production_import_id, plant_id, measurement_basis)
    REFERENCES plants_productionimport (id, plant_id, measurement_basis)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_plantsensorreading
    ADD CONSTRAINT plantsensorreading_import_plant_fk
    FOREIGN KEY (production_import_id, plant_id)
    REFERENCES plants_productionimport (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_plantregimerow
    ADD CONSTRAINT plantregimerow_regime_plant_fk
    FOREIGN KEY (regime_id, plant_id)
    REFERENCES plants_plantregime (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION refuse_plantregime_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Plant regime revisions are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantregime_immutable
    BEFORE UPDATE ON plants_plantregime
    FOR EACH ROW EXECUTE FUNCTION refuse_plantregime_update()
""",
                """
CREATE FUNCTION refuse_plantregimerow_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Plant regime rows are immutable' USING ERRCODE = '23514';
            END;
            $$
""",
                """
CREATE TRIGGER plantregimerow_immutable
    BEFORE UPDATE ON plants_plantregimerow
    FOR EACH ROW EXECUTE FUNCTION refuse_plantregimerow_update()
""",
                """
CREATE FUNCTION refuse_plantregimeevidence_update() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                RAISE EXCEPTION 'Plant regime evidence records are immutable' USING ERRCODE = '23514';
            END;
            $$
""",  # noqa: E501
                """
CREATE TRIGGER plantregimeevidence_immutable
    BEFORE UPDATE ON plants_plantregimeevidence
    FOR EACH ROW EXECUTE FUNCTION refuse_plantregimeevidence_update()
""",
                """
ALTER TABLE plants_methodissueversion
    ADD CONSTRAINT methodissueversion_issue_plant_fk
    FOREIGN KEY (issue_id, plant_id)
    REFERENCES plants_methodissue (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_methodissueversion
    ADD CONSTRAINT methodissueversion_capacity_plant_fk
    FOREIGN KEY (capacity_id, plant_id)
    REFERENCES plants_plantcapacity (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
ALTER TABLE plants_methodissuerefusal
    ADD CONSTRAINT methodissuerefusal_issue_plant_fk
    FOREIGN KEY (issue_id, plant_id)
    REFERENCES plants_methodissue (id, plant_id)
    DEFERRABLE INITIALLY DEFERRED
""",
                """
CREATE FUNCTION guard_methodissueversion() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'Stored method issue versions are immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM plants_methodissue AS parent
                    WHERE parent.id = NEW.issue_id
                      AND parent.plant_id = NEW.plant_id
                      AND parent.origin = 'live'
                      AND parent.status = 'issued'
                      AND parent.mode = 'paid'
                ) THEN
                    RAISE EXCEPTION 'Method issue versions require a live issued paid parent'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER methodissueversion_guard
    BEFORE INSERT OR UPDATE ON plants_methodissueversion
    FOR EACH ROW EXECUTE FUNCTION guard_methodissueversion()
""",
                """
CREATE FUNCTION guard_methodissuerefusal() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF TG_OP = 'UPDATE' THEN
                    RAISE EXCEPTION 'Stored method issue refusals are immutable'
                        USING ERRCODE = '23514';
                END IF;
                IF NOT EXISTS (
                    SELECT 1 FROM plants_methodissue AS parent
                    WHERE parent.id = NEW.issue_id
                      AND parent.plant_id = NEW.plant_id
                      AND parent.origin = 'live'
                      AND parent.status = 'issued'
                      AND parent.mode = 'paid'
                ) THEN
                    RAISE EXCEPTION 'Method issue refusals require a live issued paid parent'
                        USING ERRCODE = '23514';
                END IF;
                RETURN NEW;
            END;
            $$
""",
                """
CREATE TRIGGER methodissuerefusal_guard
    BEFORE INSERT OR UPDATE ON plants_methodissuerefusal
    FOR EACH ROW EXECUTE FUNCTION guard_methodissuerefusal()
""",
            ]
        ),
    ]
