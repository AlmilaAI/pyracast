from decimal import Decimal
from typing import ClassVar

import django.contrib.postgres.constraints
import django.contrib.postgres.fields.ranges
import django.db.models.deletion
import django.db.models.lookups
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db
import pyracast.plants.models
from pyracast.schema_objects import operations


def _field_sources_check(name: str, fields: tuple[str, ...]) -> models.CheckConstraint:
    allowed = " || ".join(f'@.key == "{field}"' for field in fields)
    breach = (
        f"strict $.keyvalue() ? (!({allowed}) "
        '|| @.value.type() != "string" '
        '|| (@.value != "declared" && @.value != "derived" && @.value != "assumed"))'
    )
    return models.CheckConstraint(
        condition=models.Q(
            django.db.models.lookups.Exact(pyracast.db.JsonType("field_sources"), "object"),
            models.Q(
                pyracast.db.JsonPathExists("field_sources", models.Value(breach)),
                _negated=True,
            ),
        ),
        name=name,
    )


REGIME_ROW_SOURCE_FIELDS = (
    "licence_kind",
    "licence_power_mwe",
    "licence_power_mwm",
    "connection_power_mw",
    "seller",
    "aggregator_name",
    "aggregator_code",
    "seller_other",
    "imbalance_cost_share_pct",
    "seller_fee_per_mwh",
    "seller_fee_currency",
    "scheme",
    "scheme_other",
    "scheme_version",
    "has_scheme_addition",
    "scheme_addition",
    "scheme_ends_on",
    "call_letter_reference",
    "call_letter_date",
    "connection_agreement_date",
    "acceptance_date",
    "purchase_start",
    "grid_level",
    "feeds_consumer_at_connection_point",
)
CONSUMPTION_SITE_SOURCE_FIELDS = (
    "name",
    "contract_power_kw",
    "same_metering_point",
    "subscriber_group",
    "subscriber_group_other",
    "voltage_level",
    "tariff_time_structure",
    "meter_code",
)
PARTICIPANT_SOURCE_FIELDS = ("organization_id", "name")
BALANCE_GROUP_SOURCE_FIELDS = (
    "starts_on",
    "ends_before",
    "group_name",
    "group_code",
    "damping_pct",
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("accounts", "0014_support_editing_and_changes"),
        ("plants", "0029_plant_code_run"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="BalanceGroupMembership",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_on", models.DateField()),
                ("ends_before", models.DateField(null=True)),
                ("group_name", models.CharField(max_length=200, null=True)),
                ("group_code", models.CharField(max_length=64, null=True)),
                ("damping_pct", models.DecimalField(decimal_places=4, max_digits=7, null=True)),
                ("field_sources", models.JSONField(default=dict)),
                ("recorded_at", models.DateTimeField(auto_now_add=True)),
                ("revoked_at", models.DateTimeField(null=True)),
            ],
            options={
                "ordering": ("starts_on", "id"),
            },
        ),
        migrations.CreateModel(
            name="MarketParticipant",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("organization_id", models.PositiveBigIntegerField(null=True)),
                ("name", models.CharField(max_length=200, null=True)),
                ("revision", models.PositiveIntegerField(default=1)),
                ("field_sources", models.JSONField(default=dict)),
                ("updated_at", models.DateTimeField(auto_now=True)),
            ],
        ),
        migrations.CreateModel(
            name="PlantConsumptionSite",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("position", models.PositiveSmallIntegerField()),
                ("name", models.CharField(max_length=120)),
                ("contract_power_kw", models.FloatField(null=True)),
                ("same_metering_point", models.BooleanField(null=True)),
                (
                    "subscriber_group",
                    models.CharField(
                        choices=[
                            ("residential", "Residential"),
                            ("public_private_services", "Public and private services"),
                            ("industrial", "Industrial"),
                            ("agricultural", "Agricultural"),
                            ("lighting", "Lighting"),
                            ("other", "Other"),
                        ],
                        max_length=32,
                        null=True,
                    ),
                ),
                ("subscriber_group_other", models.CharField(max_length=120, null=True)),
                (
                    "voltage_level",
                    models.CharField(
                        choices=[
                            ("low", "Low voltage"),
                            ("medium", "Medium voltage"),
                            ("high", "High voltage"),
                        ],
                        max_length=16,
                        null=True,
                    ),
                ),
                (
                    "tariff_time_structure",
                    models.CharField(
                        choices=[("single_rate", "Single-rate"), ("time_of_use", "Three-time")],
                        max_length=16,
                        null=True,
                    ),
                ),
                ("meter_code", models.CharField(max_length=64, null=True)),
                ("field_sources", models.JSONField(default=dict)),
            ],
            options={
                "ordering": ("position",),
            },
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
                        choices=[
                            ("workspace", "Workspace"),
                            ("platform", "Platform"),
                        ],
                        max_length=9,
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
                ("licence_power_mwm", models.FloatField(null=True)),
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
                ("aggregator_name", models.CharField(max_length=200, null=True)),
                ("aggregator_code", models.CharField(max_length=64, null=True)),
                ("seller_other", models.CharField(max_length=200, null=True)),
                (
                    "imbalance_cost_share_pct",
                    models.DecimalField(decimal_places=4, max_digits=7, null=True),
                ),
                (
                    "seller_fee_per_mwh",
                    models.DecimalField(decimal_places=6, max_digits=14, null=True),
                ),
                ("seller_fee_currency", models.CharField(max_length=3, null=True)),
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
                ("scheme_other", models.CharField(max_length=200, null=True)),
                ("scheme_version", models.CharField(max_length=64, null=True)),
                ("has_scheme_addition", models.BooleanField(null=True)),
                ("scheme_addition", models.CharField(max_length=200, null=True)),
                ("scheme_ends_on", models.DateField(null=True)),
                ("call_letter_reference", models.CharField(max_length=120, null=True)),
                ("call_letter_date", models.DateField(null=True)),
                ("connection_agreement_date", models.DateField(null=True)),
                ("acceptance_date", models.DateField(null=True)),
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
            ],
            options={
                "ordering": ("first_day",),
            },
        ),
        migrations.RemoveConstraint(
            model_name="plantevent",
            name="plantevent_action_chk",
        ),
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
        migrations.AddField(
            model_name="balancegroupmembership",
            name="recorded_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="balancegroupmembership",
            name="revoked_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="balancegroupmembership",
            name="tenant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="accounts.tenant"
            ),
        ),
        migrations.AddField(
            model_name="marketparticipant",
            name="tenant",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="market_participant",
                to="accounts.tenant",
            ),
        ),
        migrations.AddField(
            model_name="marketparticipant",
            name="updated_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="balancegroupmembership",
            name="participant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="balance_groups",
                to="plants.marketparticipant",
            ),
        ),
        migrations.AddField(
            model_name="plantconsumptionsite",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddField(
            model_name="plantregime",
            name="actor",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="plantregime",
            name="plant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="regime_revisions",
                to="plants.plant",
            ),
        ),
        migrations.AddField(
            model_name="plantregimeevidence",
            name="checked_by",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="plantregimeevidence",
            name="plant",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="regime_evidence",
                to="plants.plant",
            ),
        ),
        migrations.AddField(
            model_name="plantregimerow",
            name="plant",
            field=models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="plants.plant"),
        ),
        migrations.AddField(
            model_name="plantregimerow",
            name="regime",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="rows",
                to="plants.plantregime",
            ),
        ),
        migrations.AddField(
            model_name="plantconsumptionsite",
            name="regime_row",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="consumption_sites",
                to="plants.plantregimerow",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketparticipant",
            constraint=models.UniqueConstraint(
                fields=("id", "tenant"), name="marketparticipant_id_tenant_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="marketparticipant",
            constraint=models.CheckConstraint(
                condition=models.Q(("revision__gt", 0)), name="marketparticipant_revision_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="marketparticipant",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("organization_id__isnull", True),
                    models.Q(
                        ("organization_id__gte", 1), ("organization_id__lte", 9223372036854775807)
                    ),
                    _connector="OR",
                ),
                name="marketparticipant_org_id_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketparticipant",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("name__isnull", True),
                    models.Q(("name__regex", "^\\s*$"), _negated=True),
                    _connector="OR",
                ),
                name="marketparticipant_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="marketparticipant",
            constraint=_field_sources_check(
                "marketparticipant_field_sources_chk", PARTICIPANT_SOURCE_FIELDS
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_before__isnull", True),
                    ("ends_before__gt", models.F("starts_on")),
                    _connector="OR",
                ),
                name="balancegroupmembership_ends_before_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("damping_pct__isnull", True),
                    models.Q(
                        ("damping_pct__gte", Decimal("0")), ("damping_pct__lte", Decimal("100"))
                    ),
                    _connector="OR",
                ),
                name="balancegroupmembership_damping_pct_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("group_name__isnull", True),
                        models.Q(("group_name__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("group_code__isnull", True),
                        models.Q(("group_code__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                ),
                name="balancegroupmembership_nonblank_text_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("revoked_at__isnull", True), ("revoked_by__isnull", True)),
                    models.Q(("revoked_at__isnull", False), ("revoked_by__isnull", False)),
                    _connector="OR",
                ),
                name="balancegroupmembership_revocation_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(("revoked_at__isnull", True)),
                expressions=(
                    ("participant", "="),
                    (
                        pyracast.plants.models.DateRange(
                            "starts_on",
                            "ends_before",
                            django.contrib.postgres.fields.ranges.RangeBoundary(),
                        ),
                        "&&",
                    ),
                ),
                name="balancegroupmembership_period_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="balancegroupmembership",
            constraint=_field_sources_check(
                "balancegroupmembership_field_sources_chk", BALANCE_GROUP_SOURCE_FIELDS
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
            constraint=models.UniqueConstraint(
                fields=("id", "plant"), name="plantregimerow_id_plant_uniq"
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
                    ("licence_power_mwm__isnull", True),
                    models.Q(("licence_power_mwm__gt", 0), ("licence_power_mwm__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantregimerow_licence_mwm_chk",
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
                    ("imbalance_cost_share_pct__isnull", True),
                    models.Q(
                        ("imbalance_cost_share_pct__gte", Decimal("0")),
                        ("imbalance_cost_share_pct__lte", Decimal("100")),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_imbalance_share_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("seller_fee_per_mwh__isnull", True),
                    models.Q(
                        ("seller_fee_per_mwh__gte", Decimal("0")),
                        ("seller_fee_per_mwh__lt", Decimal("100000000")),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_seller_fee_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("seller_fee_per_mwh__isnull", True), ("seller_fee_currency__isnull", True)
                    ),
                    models.Q(
                        ("seller_fee_per_mwh__isnull", False),
                        ("seller_fee_currency__isnull", False),
                        ("seller_fee_currency__regex", "^[A-Z]{3}$"),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_fee_currency_chk",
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
                    models.Q(
                        ("licence_power_mwe__isnull", True), ("licence_power_mwm__isnull", True)
                    ),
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
                    models.Q(
                        ("acceptance_date__isnull", True),
                        ("call_letter_date__isnull", True),
                        ("call_letter_reference__isnull", True),
                        ("connection_agreement_date__isnull", True),
                        ("purchase_start__isnull", True),
                    ),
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
                    ("seller", "aggregator"),
                    models.Q(("aggregator_code__isnull", True), ("aggregator_name__isnull", True)),
                    _connector="OR",
                ),
                name="plantregimerow_aggregator_fields_chk",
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
                    ("seller__in", ["aggregator", "other"]),
                    models.Q(
                        ("imbalance_cost_share_pct__isnull", True),
                        ("seller_fee_currency__isnull", True),
                        ("seller_fee_per_mwh__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantregimerow_commercial_terms_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("scheme", "other"), ("scheme__isnull", False)),
                    ("scheme_other__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_scheme_other_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        models.Q(
                            ("scheme__in", ["yekdem", "yeka", "other"]),
                            ("scheme__isnull", False),
                        ),
                        models.Q(
                            ("scheme_ends_on__isnull", True), ("scheme_version__isnull", True)
                        ),
                        _connector="OR",
                    ),
                    models.Q(
                        models.Q(
                            ("scheme__in", ["yekdem", "yeka", "unlicensed_purchase", "other"]),
                            ("scheme__isnull", False),
                        ),
                        ("has_scheme_addition__isnull", True),
                        _connector="OR",
                    ),
                ),
                name="plantregimerow_scheme_details_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("has_scheme_addition", True), ("has_scheme_addition__isnull", False)),
                    ("scheme_addition__isnull", True),
                    _connector="OR",
                ),
                name="plantregimerow_scheme_addition_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("aggregator_name__isnull", True),
                        models.Q(("aggregator_name__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("aggregator_code__isnull", True),
                        models.Q(("aggregator_code__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("seller_other__isnull", True),
                        models.Q(("seller_other__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("scheme_other__isnull", True),
                        models.Q(("scheme_other__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("scheme_version__isnull", True),
                        models.Q(("scheme_version__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("scheme_addition__isnull", True),
                        models.Q(("scheme_addition__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("call_letter_reference__isnull", True),
                        models.Q(("call_letter_reference__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                ),
                name="plantregimerow_nonblank_text_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantregimerow",
            constraint=_field_sources_check(
                "plantregimerow_field_sources_chk", REGIME_ROW_SOURCE_FIELDS
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.UniqueConstraint(
                fields=("regime_row", "position"), name="plantconsumptionsite_position_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(("position__gte", 1)), name="plantconsumptionsite_position_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(("name__regex", "^\\s*$"), _negated=True),
                name="plantconsumptionsite_name_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("contract_power_kw__isnull", True),
                    models.Q(("contract_power_kw__gt", 0), ("contract_power_kw__lt", float("inf"))),
                    _connector="OR",
                ),
                name="plantconsumptionsite_contract_kw_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "subscriber_group__in",
                        [
                            "residential",
                            "public_private_services",
                            "industrial",
                            "agricultural",
                            "lighting",
                            "other",
                        ],
                    )
                ),
                name="plantconsumptionsite_subscriber_group_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(("voltage_level__in", ["low", "medium", "high"])),
                name="plantconsumptionsite_voltage_level_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(("tariff_time_structure__in", ["single_rate", "time_of_use"])),
                name="plantconsumptionsite_tariff_time_structure_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("subscriber_group", "other"), ("subscriber_group__isnull", False)),
                    ("subscriber_group_other__isnull", True),
                    _connector="OR",
                ),
                name="plantconsumptionsite_group_other_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("subscriber_group_other__isnull", True),
                        models.Q(("subscriber_group_other__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                    models.Q(
                        ("meter_code__isnull", True),
                        models.Q(("meter_code__regex", "^\\s*$"), _negated=True),
                        _connector="OR",
                    ),
                ),
                name="plantconsumptionsite_nonblank_text_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconsumptionsite",
            constraint=_field_sources_check(
                "plantconsumptionsite_field_sources_chk", CONSUMPTION_SITE_SOURCE_FIELDS
            ),
        ),
        *operations("plants", "0030_plant_regime"),
    ]
