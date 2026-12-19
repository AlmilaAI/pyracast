from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0005_calibration_preparation_due_at"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantsubmission",
            name="updated_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AlterField(
            model_name="plantsubmission",
            name="updated_at",
            field=models.DateTimeField(auto_now=True),
        ),
    ]
