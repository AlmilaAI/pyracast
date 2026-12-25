from datetime import time
from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.notifications.models


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0034_waiting_tasks_mail"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="reminderschedule",
            name="send_time",
            field=models.TimeField(
                db_default=time(9),
                default=pyracast.notifications.models.default_send_time,
            ),
        ),
    ]
