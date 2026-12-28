from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0004_centrerunstate"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(
            model_name="centrerunstate",
            name="centrerunstate_source_chk",
        ),
        migrations.AlterField(
            model_name="centrerunstate",
            name="source",
            field=models.PositiveSmallIntegerField(
                choices=[
                    (1, "ENSEMBLE"),
                    (2, "MET_OFFICE"),
                    (3, "CLOUD_LAYERS"),
                    (4, "ICON"),
                    (5, "WEATHERNEXT"),
                    (6, "IFS"),
                    (7, "AIFS"),
                    (8, "GFS"),
                ]
            ),
        ),
        migrations.AddConstraint(
            model_name="centrerunstate",
            constraint=models.CheckConstraint(
                condition=models.Q(("source__in", [1, 2, 3, 4, 5, 6, 7, 8])),
                name="centrerunstate_source_chk",
            ),
        ),
    ]
