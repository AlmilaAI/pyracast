from typing import ClassVar

from django.contrib.postgres.operations import AddConstraintNotValid, ValidateConstraint
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

# An unsent email of an earlier send time gives way to the day's 09:30 one.
CANCEL_EARLIER_SEND_TIMES = """
UPDATE notifications_notificationdelivery delivery
SET status = 'cancelled', last_error = 'cancelled_by_settings_change',
    lease_token = NULL, lease_expires_at = NULL
FROM notifications_reminderschedule schedule
JOIN regions_region region ON region.id = schedule.region_id
WHERE delivery.schedule_id = schedule.id
  AND delivery.gate = ''
  AND (delivery.scheduled_for AT TIME ZONE region.timezone)::time <> TIME '09:30'
  AND (
    delivery.status IN ('pending', 'retry')
    OR (delivery.status = 'sending' AND delivery.transmit_started_at IS NULL)
  )
"""

RENAME_UPDATE_REASONS = """
UPDATE notifications_notificationdelivery
SET update_decision_reason = CASE update_decision_reason
    WHEN 'deferred_for_regular_slot' THEN ''
    WHEN 'deferred_for_regular_handoff' THEN 'deferred_for_handoff'
    ELSE 'no_longer_material'
END
WHERE update_decision_reason IN (
    'deferred_for_regular_slot', 'deferred_for_regular_handoff', 'covered_by_regular_slot'
)
"""


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("notifications", "0026_updated_forecast_mail"),
        ("regions", "0013_region_purge_not_before"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="reminderschedule", name="reminderschedule_times_chk"
        ),
        migrations.RemoveField(model_name="reminderschedule", name="times"),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_decision_reason_chk",
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="update_decision_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("deferred_for_handoff", "Waiting for in-flight forecast email"),
                    ("no_longer_material", "Change no longer material"),
                    ("after_last_safe_dispatch", "Changed past last safe dispatch time"),
                    ("cutoff_passed", "Gate cutoff passed"),
                    ("ambiguous_predecessor", "Blocked by uncertain prior email"),
                    ("uncomparable_predecessor", "Prior email evidence incomplete"),
                    ("restored", "Suppressed after database recovery"),
                ],
                db_default="",
                default="",
                max_length=32,
            ),
        ),
        migrations.RunSQL(CANCEL_EARLIER_SEND_TIMES, migrations.RunSQL.noop),
        migrations.RunSQL(RENAME_UPDATE_REASONS, migrations.RunSQL.noop),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "update_decision_reason__in",
                        [
                            "",
                            "deferred_for_handoff",
                            "no_longer_material",
                            "after_last_safe_dispatch",
                            "cutoff_passed",
                            "ambiguous_predecessor",
                            "uncomparable_predecessor",
                            "restored",
                        ],
                    )
                ),
                name="notificationdelivery_update_decision_reason_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_decision_reason_chk",
        ),
    ]
