from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects

EIC_PATTERN = r"^[A-Z0-9-]{16}$"

MARKET_CALL_VALUES = [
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
]
ACTING_ROLES = [
    ("workspace", "Workspace"),
    ("support_visit", "Support visit"),
    ("platform", "Platform"),
    ("system", "System"),
]
ACTING_ROLE_VALUES = ["", *(value for value, _ in ACTING_ROLES)]
PROPOSAL_RESOLUTIONS = [
    ("connected", "Connected"),
    ("withdrawn", "Withdrawn"),
    ("replaced", "Replaced"),
    ("superseded", "Superseded"),
]
PROPOSAL_RESOLUTION_VALUES = ["", *(value for value, _ in PROPOSAL_RESOLUTIONS)]
DISCONNECT_CAUSES = [
    ("plant_code_changed", "Plant code changed"),
    ("code_removed", "Plant code removed"),
    ("operator", "Disconnected by hand"),
    ("bin", "Plant moved to recycle bin"),
]
DISCONNECT_CAUSE_VALUES = ["", *(value for value, _ in DISCONNECT_CAUSES)]


# Read-only classification of the pre-migration schema (plants 0026, metering 0017).
# Assigns every stored row in connection revisions, configurations, observations, connections,
# lookups, verifications and active plants with declared codes to exactly one outcome.


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("metering", "0017_manual_plan_catalogue_contradiction"),
        ("plants", "0026_capacity_row_station_count"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiasconnectionrevision",
            name="code_run_start",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="epiasconnection",
            name="disconnect_cause",
            field=models.CharField(
                blank=True, choices=DISCONNECT_CAUSES, default="", max_length=24
            ),
            preserve_default=False,
        ),
        migrations.AlterField(
            model_name="epiasconnectionrevision",
            name="code_run_start",
            field=models.PositiveIntegerField(),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    code_run_start__gte=1,
                    code_run_start__lte=models.F("meter_period_start"),
                ),
                name="epiasconnectionrevision_code_run_start_chk",
            ),
        ),
        *schema_objects.operations("metering", "0018_plant_code_proposal"),
        migrations.RemoveIndex(model_name="eiclookup", name="eiclookup_due_idx"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_declaration_uniq"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_outcome_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_declaration_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_lease_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_refusal_pair_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_refusal_status_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_matched_plant_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_manual_only_chk"),
        migrations.RemoveConstraint(
            model_name="eiclookup", name="eiclookup_manual_refusal_pair_chk"
        ),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_last_call_chk"),
        migrations.RemoveConstraint(model_name="eiclookup", name="eiclookup_manual_last_call_chk"),
        migrations.RemoveConstraint(
            model_name="eicverification", name="eicverification_identity_chk"
        ),
        migrations.RenameModel(old_name="EicLookup", new_name="PlantCodeProposal"),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="proposed_by",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="proposed_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="origin",
            field=models.CharField(blank=True, choices=ACTING_ROLES, default="", max_length=20),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_by",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_origin",
            field=models.CharField(blank=True, choices=ACTING_ROLES, default="", max_length=20),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_version",
            field=models.CharField(blank=True, default="", max_length=64),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="restored_from",
            field=models.ForeignKey(
                null=True,
                on_delete=models.deletion.PROTECT,
                related_name="+",
                to="metering.plantcodeproposal",
            ),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="operator_verified",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="resolution",
            field=models.CharField(
                blank=True, choices=PROPOSAL_RESOLUTIONS, default="", max_length=16
            ),
            preserve_default=False,
        ),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="connected_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="plantcodeproposal",
            name="parameters_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="eicverification",
            name="parameters_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.RemoveField(model_name="plantcodeproposal", name="parameters_revision"),
        migrations.RemoveField(model_name="eicverification", name="parameters_revision"),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(disconnect_cause__in=DISCONNECT_CAUSE_VALUES),
                name="epiasconnection_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(enabled=False) | models.Q(disconnect_cause=""),
                name="epiasconnection_enabled_disconnect_cause_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(eic__regex=EIC_PATTERN),
                name="epiasconnection_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="epiasconnection",
            constraint=models.UniqueConstraint(
                condition=models.Q(enabled=True) | models.Q(reconnect_required=True),
                fields=("eic",),
                name="epiasconnection_held_code_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.UniqueConstraint(
                condition=models.Q(retired_at__isnull=True),
                fields=("plant",),
                name="plantcodeproposal_open_plant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    outcome__in=["pending", "matched", "not_found", "ambiguous", "failed"]
                ),
                name="plantcodeproposal_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(origin__in=ACTING_ROLE_VALUES),
                name="plantcodeproposal_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(accepted_origin__in=ACTING_ROLE_VALUES),
                name="plantcodeproposal_accepted_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(resolution__in=PROPOSAL_RESOLUTION_VALUES),
                name="plantcodeproposal_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call__in=MARKET_CALL_VALUES),
                name="plantcodeproposal_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_last_call__in=MARKET_CALL_VALUES),
                name="plantcodeproposal_manual_last_call_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(eic__regex=EIC_PATTERN),
                name="plantcodeproposal_eic_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(lease_expires_at__isnull=True, lease_token__isnull=True)
                | models.Q(lease_expires_at__isnull=False, lease_token__isnull=False),
                name="plantcodeproposal_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(last_call="", last_call_status="")
                | (~models.Q(last_call="") & ~models.Q(last_call_status="")),
                name="plantcodeproposal_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    last_call_status__regex=r"^([1-9][0-9]{2}|timeout|network|too_large|slow_body)?$"
                ),
                name="plantcodeproposal_refusal_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=~models.Q(outcome="matched")
                | models.Q(provider_plant_id__gte=1, provider_plant_id__isnull=False),
                name="plantcodeproposal_matched_plant_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_last_call="", manual_last_call_status="")
                | (~models.Q(manual_last_call="") & ~models.Q(manual_last_call_status="")),
                name="plantcodeproposal_manual_refusal_pair_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(manual_only=False) | models.Q(lease_token__isnull=True),
                name="plantcodeproposal_manual_only_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True, resolution="")
                | (models.Q(retired_at__isnull=False) & ~models.Q(resolution="")),
                name="plantcodeproposal_retired_resolution_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(proposed_by__isnull=True, proposed_at__isnull=True, origin="")
                | (
                    models.Q(proposed_by__isnull=False, proposed_at__isnull=False)
                    & ~models.Q(origin="")
                ),
                name="plantcodeproposal_proposed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    accepted_by__isnull=True,
                    accepted_at__isnull=True,
                    accepted_origin="",
                    accepted_version="",
                )
                | (
                    models.Q(accepted_by__isnull=False, accepted_at__isnull=False)
                    & ~models.Q(accepted_origin="")
                    & ~models.Q(accepted_version="")
                ),
                name="plantcodeproposal_accepted_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    resolution="connected",
                    connected_revision__isnull=False,
                    connected_revision__gte=1,
                )
                | (~models.Q(resolution="connected") & models.Q(connected_revision__isnull=True)),
                name="plantcodeproposal_connected_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantcodeproposal",
            constraint=models.CheckConstraint(
                condition=models.Q(operator_verified=False)
                | models.Q(provider_plant_id__isnull=False, manual_error=""),
                name="plantcodeproposal_operator_verified_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="plantcodeproposal",
            index=models.Index(
                condition=models.Q(manual_only=False, outcome="pending", retired_at__isnull=True),
                fields=("available_at", "id"),
                name="plantcodeproposal_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="eicverification",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    expected_eic__regex=EIC_PATTERN,
                    provider_plant_id__gte=1,
                )
                & (
                    models.Q(settlement_plant_id__isnull=True)
                    | models.Q(settlement_plant_id__gte=1)
                )
                & (
                    models.Q(action="connect", connection_revision__isnull=True)
                    | models.Q(connection_revision__gte=1, connection_revision__isnull=False)
                ),
                name="eicverification_identity_chk",
            ),
        ),
    ]
