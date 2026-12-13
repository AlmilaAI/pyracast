from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import stored_rows

FORECAST_SERIES = [
    ("solcast", "Solcast"),
    ("open-blend-v2", "Open Blend v2"),
    ("open-blend-v3", "Open Blend v3"),
    ("open-blend-v4", "Open Blend v4"),
]
FORECAST_SERIES_VALUES = [value for value, _ in FORECAST_SERIES]

METHOD_VERSIONS = [
    ("open-blend-v2", "Open Blend v2"),
    ("open-blend-v3", "Open Blend v3"),
    ("open-blend-v4", "Open Blend v4"),
]
METHOD_VERSION_VALUES = [value for value, _ in METHOD_VERSIONS]


def refuse_v4_rows(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    has_issue = (
        stored_rows(apps, schema_editor, "plants.MethodIssue")
        .filter(version="open-blend-v4")
        .exists()
    )
    has_published = (
        stored_rows(apps, schema_editor, "plants.PublishedSeries")
        .filter(series="open-blend-v4")
        .exists()
    )
    if has_issue or has_published:
        raise RuntimeError(
            "Cannot reverse plants/0031 while open-blend-v4 rows exist "
            "in MethodIssue or PublishedSeries."
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0030_plant_regime"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="publishedseries",
            name="publishedseries_series_chk",
        ),
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_version_chk",
        ),
        migrations.AlterField(
            model_name="publishedseries",
            name="series",
            field=models.CharField(choices=FORECAST_SERIES, max_length=30),
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="version",
            field=models.CharField(choices=METHOD_VERSIONS, max_length=30),
        ),
        migrations.AddConstraint(
            model_name="publishedseries",
            constraint=models.CheckConstraint(
                condition=models.Q(series__in=FORECAST_SERIES_VALUES),
                name="publishedseries_series_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(version__in=METHOD_VERSION_VALUES),
                name="methodissue_version_chk",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_v4_rows),
    ]
