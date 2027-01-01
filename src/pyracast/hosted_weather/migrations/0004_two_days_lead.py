import datetime
from typing import Any, ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor

from pyracast.db import stored_rows

KINDS = ("single_run", "fixed_24h", "fixed_48h")
MODELS = ("icon_global", "ecmwf_ifs025", "ecmwf_aifs025_single", "gfs_global")
# What past days from 1 January 2026 on read of them.
TWO_DAYS_LEAD = ("icon_global", "gfs_global")
READ = {
    "status": "verified",
    "verified_at": datetime.datetime(2027, 1, 1, tzinfo=datetime.UTC),
    "evidence_kind": "archive_audit",
    "evidence_reference": "open-meteo-previous-runs-read-2027-01-01",
}


def write_floors(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    floors = stored_rows(apps, schema_editor, "hosted_weather.WeatherArchiveFloor")
    for model in TWO_DAYS_LEAD:
        floors.get_or_create(
            mode="paid",
            model=model,
            kind="fixed_48h",
            defaults=READ | {"floor_utc": datetime.date(2026, 1, 1)},
        )
    # The learning for 1 January reaches back to November. What an operator recorded stays.
    floors.filter(mode="paid", kind="fixed_24h", status="unverified").update(
        **READ, floor_utc=datetime.date(2025, 10, 31), revision=models.F("revision") + 1
    )


def take_floors_back(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    days = stored_rows(apps, schema_editor, "hosted_weather.WeatherExtensionDay")
    if kept := days.filter(kind="fixed_48h").count():
        raise RuntimeError(
            f"{kept} rows of hosted_weather_weatherextensionday record weather of two days' lead, "
            "which the earlier schema refuses. Nothing was changed. Keep this schema: the "
            "earlier release works on it."
        )
    stored_rows(apps, schema_editor, "hosted_weather.WeatherArchiveFloor").filter(
        kind="fixed_48h"
    ).delete()


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        ("hosted_weather", "0003_weatherservice_in_use"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="weatherpointspend",
            name="extension_whole_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="weatherarchivefloor",
            name="weatherarchivefloor_product_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherarchivefloor",
            name="weatherarchivefloor_state_chk",
        ),
        migrations.RemoveConstraint(
            model_name="weatherextensionday",
            name="weatherextensionday_product_chk",
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(mode__in=("paid", "free"), model__in=MODELS, kind__in=KINDS),
                name="weatherarchivefloor_product_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherarchivefloor",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    status="unverified",
                    floor_utc__isnull=True,
                    evidence_kind="",
                    evidence_reference="",
                    verified_at__isnull=True,
                )
                | (
                    models.Q(
                        status="verified",
                        floor_utc__isnull=False,
                        verified_at__isnull=False,
                        evidence_reference__regex=r"\S",
                    )
                    & ~models.Q(evidence_kind="")
                    & (
                        models.Q(kind="single_run", floor_utc__gte=datetime.date(2026, 4, 2))
                        | models.Q(
                            kind__in=("fixed_24h", "fixed_48h"),
                            floor_utc__lte=datetime.date(2026, 4, 4),
                        )
                    )
                ),
                name="weatherarchivefloor_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherextensionday",
            constraint=models.CheckConstraint(
                condition=models.Q(model__in=MODELS, kind__in=KINDS),
                name="weatherextensionday_product_chk",
            ),
        ),
        migrations.RunPython(write_floors, take_floors_back),
    ]
