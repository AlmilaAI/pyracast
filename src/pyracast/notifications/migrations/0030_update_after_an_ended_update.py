from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0029_provisional_forecast"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="interrupted_attempts",
            field=models.PositiveSmallIntegerField(db_default=0, default=0),
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_gate_uniq",
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    models.Q(("gate", ""), _negated=True),
                    ("status__in", ("pending", "retry", "sending")),
                ),
                fields=("schedule", "region_revision", "target_date", "gate"),
                name="notificationdelivery_update_gate_uniq",
            ),
        ),
        *operations("notifications", "0030_update_after_an_ended_update"),
    ]
