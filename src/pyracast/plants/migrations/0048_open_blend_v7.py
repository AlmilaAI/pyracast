from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

FORECAST_SERIES = [
    ("solcast", "Solcast"),
    ("open-blend-v2", "Open Blend v2"),
    ("open-blend-v3", "Open Blend v3"),
    ("open-blend-v4", "Open Blend v4"),
    ("open-blend-v5", "Open Blend v5"),
    ("open-blend-v5-shared", "Open Blend v5 shared"),
    ("open-blend-v6", "Open Blend v6"),
    ("open-blend-v7", "Open Blend v7"),
]


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0047_open_blend_v6"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="methodissue", name="methodissue_version_chk"),
        migrations.AlterField(
            model_name="methodissue",
            name="version",
            field=models.CharField(max_length=30),
        ),
        migrations.RemoveConstraint(
            model_name="publishedseries", name="publishedseries_series_chk"
        ),
        migrations.AlterField(
            model_name="publishedseries",
            name="series",
            field=models.CharField(choices=FORECAST_SERIES, max_length=30),
        ),
        migrations.AddConstraint(
            model_name="publishedseries",
            constraint=models.CheckConstraint(
                condition=models.Q(series__in=[value for value, _ in FORECAST_SERIES]),
                name="publishedseries_series_chk",
            ),
        ),
    ]
