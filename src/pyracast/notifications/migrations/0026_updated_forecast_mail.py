from typing import ClassVar

import django.db.models.deletion
from django.contrib.postgres.operations import AddConstraintNotValid, ValidateConstraint
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("notifications", "0025_delivery_figure_identity"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_schedule_scheduled_for_uniq",
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="cutoff_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="gate",
            field=models.CharField(
                blank=True,
                choices=[("sale", "Before 12:30 bids"), ("plan", "Before 15:30 plan")],
                db_default="",
                default="",
                max_length=8,
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="predecessor",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="notifications.notificationdelivery",
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="source_changed_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="target_date",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="update_decision_reason",
            field=models.CharField(
                blank=True,
                choices=[
                    ("deferred_for_regular_slot", "Waiting for scheduled forecast email"),
                    ("deferred_for_regular_handoff", "Waiting for in-flight forecast email"),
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
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.UniqueConstraint(
                condition=models.Q(("gate", "")),
                fields=("schedule", "scheduled_for"),
                name="notificationdelivery_schedule_scheduled_for_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.UniqueConstraint(
                condition=models.Q(("gate", ""), _negated=True),
                fields=("schedule", "region_revision", "target_date", "gate"),
                name="notificationdelivery_update_gate_uniq",
            ),
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("gate__in", ["", "sale", "plan"])),
                name="notificationdelivery_gate_chk",
            ),
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "update_decision_reason__in",
                        [
                            "",
                            "deferred_for_regular_slot",
                            "deferred_for_regular_handoff",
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
        AddConstraintNotValid(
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
                        ("snapshot__isnull", True),
                        ("source_changed_at__isnull", False),
                        ("target_date__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_update_gate_shape_chk",
            ),
        ),
        ValidateConstraint(model_name="notificationdelivery", name="notificationdelivery_gate_chk"),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_decision_reason_chk",
        ),
        ValidateConstraint(
            model_name="notificationdelivery", name="notificationdelivery_update_gate_shape_chk"
        ),
        *operations("notifications", "0026_updated_forecast_mail"),
    ]
