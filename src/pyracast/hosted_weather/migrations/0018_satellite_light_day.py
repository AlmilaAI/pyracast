from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0017_satellite_backfill_usage"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="SatelliteLightDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("latitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("longitude", models.DecimalField(decimal_places=2, max_digits=5)),
                ("utc_date", models.DateField()),
                ("ghi_wm2", models.JSONField()),
                ("cell_latitude", models.FloatField()),
                ("cell_longitude", models.FloatField()),
                ("request", models.JSONField()),
                ("fetched_at", models.DateTimeField()),
            ],
            options={
                "indexes": [models.Index(fields=["utc_date"], name="satellitelightday_date_idx")],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("latitude", "longitude", "utc_date"),
                        name="satellitelightday_point_day_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("latitude__range", (-90, 90)), ("longitude__range", (-180, 180))
                        ),
                        name="satellitelightday_point_chk",
                    ),
                ],
            },
        ),
    ]
