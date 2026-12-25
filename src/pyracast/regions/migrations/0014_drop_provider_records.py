from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, stored_rows
from pyracast.schema_objects import operations

PROVIDER_ACTIONS = (
    "binding_configured",
    "collection_schedule_updated",
    "connection_validated",
    "connection_validation_failed",
    "historical_reference_imported",
    "provider_account_created",
    "provider_cooldown_cleared",
    "provider_secret_rotated",
    "reference_capacity_normalized",
)


def delete_provider_events(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    events = stored_rows(apps, editor, "regions.AuditEvent")
    events.filter(Q(provider_account__isnull=False) | Q(action__in=PROVIDER_ACTIONS)).delete()
    for event in events.filter(details__has_key="binding_id").only("details"):
        del event.details["binding_id"]
        event.save(update_fields=("details",))
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("connections", "0005_provider_account_key_fingerprint"),
        ("notifications", "0033_drop_provider_snapshots"),
        ("regions", "0013_region_purge_not_before"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(delete_provider_events, migrations.RunPython.noop),
        *operations("regions", "0014_drop_provider_records"),
        migrations.RemoveConstraint(
            model_name="region",
            name="region_purge_found_chk",
        ),
        migrations.RemoveField(model_name="region", name="purge_bindings"),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("purge_plant_ids__isnull", True), ("purge_started_at__isnull", True)),
                    models.Q(
                        ("purge_plant_ids__isnull", False), ("purge_started_at__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="region_purge_found_chk",
            ),
        ),
        migrations.RemoveField(model_name="region", name="approved_binding"),
        migrations.RemoveConstraint(
            model_name="auditevent",
            name="auditevent_target_chk",
        ),
        migrations.RemoveField(model_name="auditevent", name="provider_account"),
        migrations.AlterField(
            model_name="auditevent",
            name="region",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="regions.region"
            ),
        ),
        migrations.RemoveConstraint(
            model_name="auditevent",
            name="auditevent_action_chk",
        ),
        migrations.AlterField(
            model_name="auditevent",
            name="action",
            field=models.CharField(
                choices=[
                    ("region_created", "Plant sent for approval"),
                    ("region_renamed", "Plant renamed"),
                    ("location_change_requested", "Location change requested"),
                    ("location_change_approved", "Location change approved"),
                    ("location_change_rejected", "Location change rejected"),
                    ("location_change_withdrawn", "Location change withdrawn"),
                    (
                        "location_change_rebased",
                        "Location change request moved to the new revision",
                    ),
                    ("region_approved", "Plant approved"),
                    ("region_rejected", "Plant not approved"),
                    ("region_suspended", "Plant suspended"),
                    ("region_resubmitted", "Plant sent for approval again"),
                    ("region_trashed", "Plant moved to recycle bin"),
                    ("region_restored", "Plant restored"),
                    ("reminder_schedule_updated", "Forecast email updated"),
                ],
                max_length=40,
            ),
        ),
        migrations.AddConstraint(
            model_name="auditevent",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "action__in",
                        [
                            "region_created",
                            "region_renamed",
                            "location_change_requested",
                            "location_change_approved",
                            "location_change_rejected",
                            "location_change_withdrawn",
                            "location_change_rebased",
                            "region_approved",
                            "region_rejected",
                            "region_suspended",
                            "region_resubmitted",
                            "region_trashed",
                            "region_restored",
                            "reminder_schedule_updated",
                        ],
                    )
                ),
                name="auditevent_action_chk",
            ),
        ),
    ]
