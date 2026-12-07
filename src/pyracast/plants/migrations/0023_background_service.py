from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("plants", "0022_system_metering")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plant",
            name="last_background_served_at",
            field=models.DateTimeField(null=True),
        ),
    ]
