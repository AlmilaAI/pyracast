from typing import ClassVar

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, forget_content_types, stored_rows
from pyracast.schema_objects import operations


def delete_calibration_events(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    events = stored_rows(apps, editor, "plants.PlantEvent")
    events.filter(action__startswith="calibration").delete()
    # A revision that changed only the provider's binding keeps its event, with no field named.
    for event in events.filter(details__changed_fields__contains=["binding"]).only("details"):
        event.details["changed_fields"].remove("binding")
        event.save(update_fields=("details",))
    forget_content_types(
        apps,
        editor,
        Q(
            app_label="plants",
            model__in=(
                "calibrationactivation",
                "calibrationrun",
                "forecastissuance",
                "publishedseries",
            ),
        ),
    )
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("admin", "0003_logentry_add_action_flag_choices"),
        ("connections", "0005_provider_account_key_fingerprint"),
        ("forecasts", "0015_remove_collection_phase"),
        ("plants", "0046_open_blend_v5_shared"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(delete_calibration_events, migrations.RunPython.noop),
        *operations("plants", "0047_drop_calibration"),
        migrations.DeleteModel(name="ForecastIssuance"),
        migrations.DeleteModel(name="PublishedSeries"),
        migrations.RemoveField(model_name="calibrationrun", name="comparison_activation"),
        migrations.DeleteModel(name="CalibrationActivation"),
        migrations.DeleteModel(name="CalibrationRun"),
        migrations.RemoveConstraint(
            model_name="plantconfiguration", name="plantconfiguration_id_binding_uniq"
        ),
        migrations.RemoveField(model_name="plantconfiguration", name="binding"),
        migrations.RemoveConstraint(model_name="plant", name="plant_automation_chk"),
        migrations.RemoveField(model_name="plant", name="automatic_calibration_enabled"),
        migrations.RemoveField(model_name="plant", name="automatic_calibration_enabled_by"),
        migrations.RemoveField(model_name="plant", name="calibration_preparation_due_at"),
        migrations.RemoveField(model_name="plant", name="next_calibration_check_at"),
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
    ]
