from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("metering", "0012_production_admission")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiascollectionjob",
            name="dispatched_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="background",
            field=models.BooleanField(default=False),
        ),
    ]
