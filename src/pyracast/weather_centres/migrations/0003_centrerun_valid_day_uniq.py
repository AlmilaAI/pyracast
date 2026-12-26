from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0002_point_history"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(
            model_name="centrerun",
            name="centrerun_run_uniq",
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.UniqueConstraint(
                fields=("source", "starts_at", "day", "part"), name="centrerun_run_uniq"
            ),
        ),
    ]
