from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("orchestration", "0002_health_faults"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="dispatcherstatus",
            name="phase",
            field=models.CharField(
                choices=[
                    ("method", "Forecast"),
                    ("reconcile", "Plant preparation"),
                    ("background", "Background work"),
                    ("outage_detection", "Outage detection"),
                    ("notifications", "Notifications"),
                    ("retention", "Retention"),
                    ("metering", "Metering"),
                ],
                max_length=20,
                primary_key=True,
                serialize=False,
            ),
        ),
    ]
