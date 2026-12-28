from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0002_kept_past"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="keptpast",
            name="finished_at",
            field=models.DateTimeField(null=True),
        ),
    ]
