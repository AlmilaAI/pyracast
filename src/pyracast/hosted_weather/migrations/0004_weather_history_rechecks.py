from datetime import UTC, datetime, timedelta
from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import RenameInPlace, RenameModelWithGeneratedNames, stored_rows

GENERATED_CONSTRAINTS = (
    "pkey",
    "id_not_null",
    "latitude_not_null",
    "longitude_not_null",
    "mode_not_null",
    "model_not_null",
    "kind_not_null",
    "first_hour_not_null",
    "recorded_at_not_null",
)


def migrate_fixed_rechecks(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    loads = stored_rows(apps, schema_editor, "hosted_weather.WeatherHistoryLoad")
    for load in loads.exclude(set_aside={}).only("set_aside", "created_at").iterator():
        markers: dict[str, dict[str, object]] = load.set_aside
        legacy = [entry for entry in markers.values() if "refused" in entry]
        if not legacy:
            continue
        earliest = load.created_at.astimezone(UTC) + timedelta(days=30)
        for entry in legacy:
            existing = entry.get("recheck_at")
            if entry.pop("refused") is True and (
                not isinstance(existing, str) or datetime.fromisoformat(existing) < earliest
            ):
                entry["recheck_at"] = earliest.isoformat()
        load.save(update_fields=("set_aside",))


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0003_weather_history"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="weatherhistoryload",
            name="no_data_count",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="next_trial_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="weatherhistoryload",
            constraint=models.CheckConstraint(
                condition=models.Q(no_data_count__range=(0, 19), next_trial_at__isnull=True)
                | models.Q(no_data_count=20, next_trial_at__isnull=False),
                name="weatherhistoryload_trial_chk",
            ),
        ),
        RenameModelWithGeneratedNames(
            old_name="HostedRunAbsence",
            new_name="HostedRunRecheck",
            generated=GENERATED_CONSTRAINTS,
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_key_uniq",
            models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "model", "kind", "first_hour"),
                name="hostedrunrecheck_key_uniq",
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_kind_chk",
            models.CheckConstraint(
                condition=models.Q(kind="single_run"), name="hostedrunrecheck_kind_chk"
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_mode_chk",
            models.CheckConstraint(
                condition=models.Q(mode__in=["paid", "free"]), name="hostedrunrecheck_mode_chk"
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_model_chk",
            models.CheckConstraint(
                condition=models.Q(
                    model__in=[
                        "icon_global",
                        "ecmwf_ifs025",
                        "ecmwf_aifs025_single",
                        "gfs_global",
                    ]
                ),
                name="hostedrunrecheck_model_chk",
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_point_chk",
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="hostedrunrecheck_point_chk",
            ),
        ),
        migrations.RunPython(migrate_fixed_rechecks, migrations.RunPython.noop),
    ]
