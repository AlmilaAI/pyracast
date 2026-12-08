from typing import ClassVar

from django.contrib.postgres.operations import ValidateConstraint
from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0020_prepared_message_before_marker_not_valid"),
    ]

    operations: ClassVar[list[Operation]] = [
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_prepared_message_chk",
        ),
    ]
