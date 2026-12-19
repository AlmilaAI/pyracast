from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0007_plant_parameters_revision"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="calibrationrun",
            name="available_at",
            field=models.DateTimeField(null=True),
        ),
    ]
