from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0002_point_history"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="weatherservice",
            name="in_use",
            field=models.BooleanField(db_default=True, default=True),
        ),
        migrations.AddField(
            model_name="weatherservice",
            name="in_use_changed_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="weatherservice",
            name="free_satellite_charges",
            field=models.JSONField(
                db_default=models.Value([], output_field=models.JSONField()), default=list
            ),
        ),
    ]
