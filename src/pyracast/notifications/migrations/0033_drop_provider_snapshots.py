from typing import ClassVar

from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.migrations.state import StateApps
from django.db.models import Q

from pyracast.db import check_deferred_constraints, stored_rows
from pyracast.schema_objects import operations


def forget_provider_messages(apps: StateApps, editor: BaseDatabaseSchemaEditor) -> None:
    stored_rows(apps, editor, "notifications.NotificationDelivery").filter(
        Q(snapshot__isnull=False) | Q(forecast_kind="saved_partial")
    ).update(
        snapshot=None,
        prepared_message=None,
        forecast_kind="",
        forecast_complete=None,
        prepared_at=None,
    )
    check_deferred_constraints(editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [("notifications", "0032_updates_throughout_the_day")]

    operations: ClassVar[list[Operation]] = [
        *operations("notifications", "0033_drop_provider_snapshots"),
        migrations.RunPython(forget_provider_messages, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_one_forecast_source_chk",
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_gate_shape_chk",
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("cutoff_at__isnull", True),
                        ("gate", ""),
                        ("predecessor__isnull", True),
                        ("source_changed_at__isnull", True),
                        ("target_date__isnull", True),
                        ("update_decision_reason", ""),
                    ),
                    models.Q(
                        models.Q(("gate", ""), _negated=True),
                        ("cutoff_at__isnull", False),
                        ("predecessor__isnull", False),
                        ("preparation_deadline__lte", models.F("cutoff_at")),
                        ("scheduled_for__lte", models.F("cutoff_at")),
                        ("source_changed_at__isnull", False),
                        ("target_date__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_update_gate_shape_chk",
            ),
        ),
        migrations.RemoveField(
            model_name="notificationdelivery",
            name="snapshot",
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_forecast_kind_chk",
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="forecast_kind",
            field=models.CharField(
                blank=True,
                choices=[
                    ("current", "Current forecast"),
                    ("saved_complete", "Saved complete forecast"),
                    ("unavailable", "Unavailable"),
                ],
                default="",
                max_length=14,
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("forecast_kind__in", ["", "current", "saved_complete", "unavailable"])
                ),
                name="notificationdelivery_forecast_kind_chk",
            ),
        ),
    ]
