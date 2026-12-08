from typing import ClassVar

from django.contrib.postgres.operations import AddConstraintNotValid
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0019_mailbox_only_bcc"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_prepared_message_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=~models.Q(status="sending")
                | models.Q(transmit_started_at__isnull=True)
                | models.Q(prepared_message__isnull=False),
                name="notificationdelivery_prepared_message_chk",
            ),
        ),
    ]
