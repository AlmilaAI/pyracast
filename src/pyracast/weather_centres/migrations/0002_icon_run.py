from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0001_initial"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="centrerun",
            name="centrerun_source_chk",
        ),
        migrations.RemoveConstraint(
            model_name="centrerun",
            name="centrerun_road_chk",
        ),
        migrations.AlterField(
            model_name="centrerun",
            name="road",
            field=models.CharField(
                blank=True,
                choices=[("google", "GOOGLE"), ("aws", "AWS"), ("azure", "AZURE"), ("dwd", "DWD")],
                default="",
                max_length=6,
            ),
        ),
        migrations.AlterField(
            model_name="centrerun",
            name="source",
            field=models.PositiveSmallIntegerField(
                choices=[(1, "ENSEMBLE"), (2, "MET_OFFICE"), (3, "CLOUD_LAYERS"), (4, "ICON")]
            ),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.CheckConstraint(
                condition=models.Q(("source__in", [1, 2, 3, 4])), name="centrerun_source_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.CheckConstraint(
                condition=models.Q(("road__in", ["", "google", "aws", "azure", "dwd"])),
                name="centrerun_road_chk",
            ),
        ),
    ]
