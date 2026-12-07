from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("notifications", "0016_delivery_region_revision")]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="reminderschedule", name="reminderschedule_hidden_by_departure_chk"
        ),
        migrations.RemoveField(model_name="reminderschedule", name="hidden_by_departure"),
    ]
