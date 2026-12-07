from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0018_delivery_today_issue"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="reminderrecipient",
            name="address_only_bcc",
            field=models.BooleanField(default=False),
        ),
        migrations.AddConstraint(
            model_name="reminderrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(address_only_bcc=False) | models.Q(role="bcc"),
                name="reminderrecipient_address_only_bcc_chk",
            ),
        ),
    ]
