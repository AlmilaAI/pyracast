from itertools import batched
from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects
from pyracast.db import stored_rows
from pyracast.hosted_weather.grid_archive import archive_comparisons


def backfill_weather_grid_changes(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    runs = stored_rows(apps, schema_editor, "hosted_weather.HostedRun")
    changes = stored_rows(apps, schema_editor, "hosted_weather.WeatherGridChange")
    transitions = (
        changes.model(
            before_id=before.pk,
            after_id=after.pk,
            detected_at=after.evidence.received_at or after.fetched_at,
        )
        for before, after, result in archive_comparisons(runs)
        if before is not None and result != "unchanged"
    )
    for batch in batched(transitions, 500, strict=False):
        changes.bulk_create(batch, ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0006_weather_acquisition_coordination"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="WeatherGridChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("detected_at", models.DateTimeField()),
                (
                    "after",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="grid_changes_after",
                        to="hosted_weather.hostedrunevidence",
                    ),
                ),
                (
                    "before",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="grid_changes_before",
                        to="hosted_weather.hostedrunevidence",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="WeatherGridDisposition",
            fields=[
                (
                    "change",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.PROTECT,
                        primary_key=True,
                        related_name="disposition",
                        serialize=False,
                        to="hosted_weather.weathergridchange",
                    ),
                ),
                (
                    "reason",
                    models.CharField(
                        choices=[
                            ("provider_grid_update", "Provider grid or elevation update reviewed"),
                            ("history_checked", "Series history checked; continuing"),
                            ("cause_unknown", "Cause unknown; reviewed"),
                        ],
                        max_length=32,
                    ),
                ),
                ("reviewed_at", models.DateTimeField()),
                (
                    "actor",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="weather_grid_dispositions",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.AddIndex(
            model_name="weathergridchange",
            index=models.Index(fields=["-detected_at", "-id"], name="weathergridchange_det_idx"),
        ),
        migrations.AddConstraint(
            model_name="weathergridchange",
            constraint=models.UniqueConstraint(
                fields=("before", "after"), name="weathergridchange_pair_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="weathergridchange",
            constraint=models.CheckConstraint(
                condition=models.Q(("before", models.F("after")), _negated=True),
                name="weathergridchange_distinct_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="weathergriddisposition",
            index=models.Index(fields=["reviewed_at"], name="weathergriddisposition_at_idx"),
        ),
        migrations.AddConstraint(
            model_name="weathergriddisposition",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("reason__in", ["provider_grid_update", "history_checked", "cause_unknown"])
                ),
                name="weathergriddisposition_reason_chk",
            ),
        ),
        *schema_objects.operations("hosted_weather", "0007_weather_grid_changes"),
        migrations.RunPython(backfill_weather_grid_changes, migrations.RunPython.noop),
    ]
