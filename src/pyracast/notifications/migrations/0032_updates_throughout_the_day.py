from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar = [("notifications", "0031_mail_time_and_updates")]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="reminderschedule",
            name="updates",
            field=models.CharField(
                choices=[
                    ("none", "Do not send again"),
                    ("plan", "Send again until 15:30"),
                    ("day", "Send again throughout the day"),
                ],
                db_default="plan",
                default="plan",
                max_length=4,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="reminderschedule", name="reminderschedule_updates_chk"
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(("updates__in", ["none", "plan", "day"])),
                name="reminderschedule_updates_chk",
            ),
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="gate",
            field=models.CharField(
                blank=True,
                choices=[
                    ("sale", "Before 12:30 bids"),
                    ("plan", "Before 15:30 plan"),
                    ("day", "Between 15:30 and 20:00"),
                ],
                db_default="",
                default="",
                max_length=8,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery", name="notificationdelivery_gate_chk"
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("gate__in", ["", "sale", "plan", "day"])),
                name="notificationdelivery_gate_chk",
            ),
        ),
        *operations("notifications", "0032_updates_throughout_the_day"),
    ]
