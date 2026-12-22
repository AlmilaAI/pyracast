from typing import ClassVar

from django.contrib.postgres.operations import AddConstraintNotValid, ValidateConstraint
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

# A local day keeps one regular email: an open one gives way to any that went or may have gone out,
# and to a later open one.
KEEP_ONE_REGULAR_EMAIL_A_DAY = """
UPDATE notifications_notificationdelivery delivery
SET status = 'cancelled', last_error = 'cancelled_by_settings_change',
    lease_token = NULL, lease_expires_at = NULL
FROM notifications_reminderschedule schedule
JOIN regions_region region ON region.id = schedule.region_id
WHERE delivery.schedule_id = schedule.id
  AND delivery.gate = ''
  AND (
    delivery.status IN ('pending', 'retry')
    OR (delivery.status = 'sending' AND delivery.transmit_started_at IS NULL)
  )
  AND EXISTS (
    SELECT FROM notifications_notificationdelivery other
    WHERE other.schedule_id = delivery.schedule_id
      AND other.id <> delivery.id
      AND other.gate = ''
      AND (other.scheduled_for AT TIME ZONE region.timezone)::date
        = (delivery.scheduled_for AT TIME ZONE region.timezone)::date
      AND (
        other.status IN ('sent', 'uncertain')
        OR other.last_error = 'restored'
        OR (other.status = 'sending' AND other.transmit_started_at IS NOT NULL)
        OR (
          other.status IN ('pending', 'retry', 'sending')
          AND other.scheduled_for > delivery.scheduled_for
        )
      )
  )
"""

RENAME_UPDATE_REASONS = """
UPDATE notifications_notificationdelivery
SET update_decision_reason = CASE update_decision_reason
    WHEN 'deferred_for_regular_slot' THEN ''
    WHEN 'deferred_for_regular_handoff' THEN 'deferred_for_handoff'
    ELSE 'no_longer_material'
END
WHERE update_decision_reason IN ('deferred_for_regular_slot', 'deferred_for_regular_handoff')
  OR (
    update_decision_reason = 'covered_by_regular_slot'
    AND status IN ('pending', 'retry', 'sending')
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
                    ("covered_by_regular_slot", "Covered by scheduled forecast email"),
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
        migrations.RunSQL(KEEP_ONE_REGULAR_EMAIL_A_DAY, migrations.RunSQL.noop),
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
                            "covered_by_regular_slot",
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
