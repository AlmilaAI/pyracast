from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.utils import timezone

from pyracast.db import stored_rows

ROADS = ("paid", "store", "free")


def open_store(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    now = timezone.now()
    service = stored_rows(apps, schema_editor, "hosted_weather.WeatherService").create(mode="store")
    service.active_terms = stored_rows(apps, schema_editor, "hosted_weather.WeatherTerms").create(
        service=service,
        version=1,
        verified=True,
        reset_kind="rolling_free",
        recorded_at=now,
        effective_from=now,
    )
    service.save(using=schema_editor.connection.alias, update_fields=("active_terms",))


def close_store(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Possible only until the store has brought its first run: receipts are never deleted."""
    services = stored_rows(apps, schema_editor, "hosted_weather.WeatherService")
    terms = stored_rows(apps, schema_editor, "hosted_weather.WeatherTerms")
    guard = "ALTER TABLE hosted_weather_weatherterms {} TRIGGER weatherterms_lifecycle"
    schema_editor.execute(guard.format("DISABLE"))
    services.filter(mode="store").update(active_terms=None)
    terms.filter(service__mode="store").delete()
    services.filter(mode="store").delete()
    schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")
    schema_editor.execute(guard.format("ENABLE"))


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0018_satellite_light_day"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="weatherservice", name="weatherservice_mode_chk"),
        migrations.AlterField(
            model_name="weatherservice",
            name="mode",
            field=models.CharField(
                choices=[(road, road) for road in ROADS], max_length=5, unique=True
            ),
        ),
        migrations.AddConstraint(
            model_name="weatherservice",
            constraint=models.CheckConstraint(
                condition=models.Q(mode__in=ROADS, credential_generation__gte=1),
                name="weatherservice_mode_chk",
            ),
        ),
        migrations.RunPython(open_store, close_store),
    ]
