from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

SOURCES = [
    (1, "ENSEMBLE"),
    (2, "MET_OFFICE"),
    (3, "CLOUD_LAYERS"),
    (4, "ICON"),
    (5, "WEATHERNEXT"),
]
ROADS = [
    ("google", "GOOGLE"),
    ("aws", "AWS"),
    ("azure", "AZURE"),
    ("paid", "PAID"),
    ("dwd", "DWD"),
]


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0002_weathernext"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="centrerun", name="centrerun_source_chk"),
        migrations.RemoveConstraint(model_name="centrerun", name="centrerun_road_chk"),
        migrations.AlterField(
            model_name="centrerun",
            name="source",
            field=models.PositiveSmallIntegerField(choices=SOURCES),
        ),
        migrations.AlterField(
            model_name="centrerun",
            name="road",
            field=models.CharField(blank=True, choices=ROADS, default="", max_length=6),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.CheckConstraint(
                condition=models.Q(source__in=[source for source, _ in SOURCES]),
                name="centrerun_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.CheckConstraint(
                condition=models.Q(road__in=["", *(road for road, _ in ROADS)]),
                name="centrerun_road_chk",
            ),
        ),
    ]
