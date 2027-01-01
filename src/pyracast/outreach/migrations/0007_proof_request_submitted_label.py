from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("outreach", "0006_register"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="proofrequest",
            name="status",
            field=models.CharField(
                choices=[
                    ("submitted", "New"),
                    ("verified", "Verified"),
                    ("released", "Released"),
                    ("insufficient_history", "Waiting for settlement"),
                    ("declined", "Declined"),
                    ("expired", "Expired"),
                ],
                default="submitted",
                max_length=20,
            ),
        ),
    ]
