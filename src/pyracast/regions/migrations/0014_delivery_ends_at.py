from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

ACTIONS = [
    ("region_created", "Plant sent for approval"),
    ("region_renamed", "Plant renamed"),
    ("location_change_requested", "Location change requested"),
    ("location_change_approved", "Location change approved"),
    ("location_change_rejected", "Location change rejected"),
    ("location_change_withdrawn", "Location change withdrawn"),
    ("location_change_rebased", "Location change request moved to the new revision"),
    ("binding_configured", "Provider connection configured"),
    ("connection_validated", "Provider connection validated"),
    ("connection_validation_failed", "Provider connection validation failed"),
    ("region_approved", "Plant approved"),
    ("region_rejected", "Plant not approved"),
    ("region_suspended", "Plant suspended"),
    ("region_resubmitted", "Plant sent for approval again"),
    ("region_trashed", "Plant moved to recycle bin"),
    ("region_restored", "Plant restored"),
    ("collection_schedule_updated", "Forecast update times changed"),
    ("reminder_schedule_updated", "Forecast email updated"),
    ("delivery_ended", "Forecast delivery turned off"),
    ("delivery_resumed", "Forecast delivery turned on again"),
    ("historical_reference_imported", "Historical reference imported"),
    ("reference_capacity_normalized", "Reference capacity normalized"),
    ("provider_account_created", "Provider account created"),
    ("provider_secret_rotated", "Provider key rotated"),
    ("provider_cooldown_cleared", "Provider request pause cleared"),
]


class Migration(migrations.Migration):
    dependencies: ClassVar = [("regions", "0013_region_purge_not_before")]

    # Adds two audit actions; every stored row keeps its value, which the new check still admits.
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="region",
            name="delivery_ends_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="auditevent",
            name="auditevent_action_chk",
        ),
        migrations.AlterField(
            model_name="auditevent",
            name="action",
            field=models.CharField(choices=ACTIONS, max_length=40),
        ),
        migrations.AddConstraint(
            model_name="auditevent",
            constraint=models.CheckConstraint(
                condition=models.Q(("action__in", [value for value, _ in ACTIONS])),
                name="auditevent_action_chk",
            ),
        ),
    ]
