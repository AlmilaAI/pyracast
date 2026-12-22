from typing import ClassVar

import django.utils.timezone
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0039_forecast_updates"),
    ]

    operations: ClassVar[list[Operation]] = [
        # Existing plants are checked once, which finds the stops that are open today.
        migrations.AddField(
            model_name="plant",
            name="next_stop_check_at",
            field=models.DateTimeField(blank=True, default=django.utils.timezone.now, null=True),
            preserve_default=False,
        ),
    ]
