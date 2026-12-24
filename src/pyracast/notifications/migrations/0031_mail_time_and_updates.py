from datetime import time
from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

SEND_TIMES = tuple(time(*divmod(minute, 60)) for minute in range(9 * 60, 20 * 60 + 1, 30))


class Migration(migrations.Migration):
    dependencies: ClassVar = [("notifications", "0030_update_after_an_ended_update")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="reminderschedule",
            name="send_time",
            field=models.TimeField(db_default=time(9), default=time(9)),
        ),
        migrations.AddField(
            model_name="reminderschedule",
            name="updates",
            field=models.CharField(
                choices=[("none", "Do not send again"), ("plan", "Send again until 15:30")],
                db_default="plan",
                default="plan",
                max_length=4,
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(("updates__in", ["none", "plan"])),
                name="reminderschedule_updates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="reminderschedule",
            constraint=models.CheckConstraint(
                condition=models.Q(("send_time__in", SEND_TIMES)),
                name="reminderschedule_send_time_chk",
            ),
        ),
    ]
