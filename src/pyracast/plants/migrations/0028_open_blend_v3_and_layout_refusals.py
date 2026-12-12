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
]
FORECAST_SERIES_VALUES = [value for value, _ in FORECAST_SERIES]

METHOD_VERSIONS = [
    ("open-blend-v2", "Open Blend v2"),
    ("open-blend-v3", "Open Blend v3"),
]
METHOD_VERSION_VALUES = [value for value, _ in METHOD_VERSIONS]

METHOD_ISSUE_STATUSES = [
    ("issued", "Issued"),
    ("too_few_members", "Too few members"),
    ("short_meter_history", "Short meter history"),
    ("short_analog_history", "Short analog history"),
    ("missing_hours", "Missing hours"),
    ("no_configuration", "No configuration"),
    ("unsupported_mounting", "Unsupported mounting"),
    ("undeclared_array_direction", "Array direction not declared"),
    ("unsupported_export_limit", "Unsupported export limit"),
    ("missing_inverter_capacity", "Inverter capacity not known"),
    ("unsupported_site_equipment", "Unsupported site equipment"),
    ("facts_incomplete", "Incomplete plant facts"),
    ("method_error", "Method error"),
    ("attempts_exhausted", "Attempts exhausted"),
]
METHOD_ISSUE_STATUS_VALUES = [value for value, _ in METHOD_ISSUE_STATUSES]

NEW_REFUSAL_STATUSES = ("undeclared_array_direction", "missing_inverter_capacity")


def refuse_v3_or_new_status_rows(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    has_issue = (
        stored_rows(apps, schema_editor, "plants.MethodIssue")
        .filter(models.Q(version="open-blend-v3") | models.Q(status__in=NEW_REFUSAL_STATUSES))
        .exists()
    )
    has_published = (
        stored_rows(apps, schema_editor, "plants.PublishedSeries")
        .filter(series="open-blend-v3")
        .exists()
    )
    if has_issue or has_published:
        raise RuntimeError(
            "Cannot reverse plants/0028 while open-blend-v3 or new layout-refusal rows exist "
            "in MethodIssue or PublishedSeries."
        )


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0027_capacity_layout"),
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
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_status_chk",
        ),
        migrations.RemoveConstraint(
            model_name="methodissue",
            name="methodissue_slot_day_uniq",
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
        migrations.AlterField(
            model_name="methodissue",
            name="status",
            field=models.CharField(choices=METHOD_ISSUE_STATUSES, max_length=30),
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
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(status__in=METHOD_ISSUE_STATUS_VALUES),
                name="methodissue_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.UniqueConstraint(
                fields=("plant", "slot_at", "target_date"),
                name="methodissue_slot_day_uniq",
            ),
        ),
        migrations.RunPython(migrations.RunPython.noop, refuse_v3_or_new_status_rows),
    ]
