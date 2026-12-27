from typing import Any, ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation
from django.db.models.functions import Now


def _request_checks(apps: Any, schema_editor: Any) -> None:
    db = schema_editor.connection.alias
    losses = apps.get_model("incidents", "PlantIncident").objects.using(db)
    open_partials = losses.filter(
        effect__in=("stations_out", "reduced_capacity"),
        ends_at__isnull=True,
        cancelled_at__isnull=True,
    )
    apps.get_model("plants", "Plant").objects.using(db).filter(
        pk__in=open_partials.values("plant_id"), next_stop_check_at__isnull=True
    ).update(next_stop_check_at=Now())


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0002_partiallosscontradiction"),
        ("plants", "0002_productionobservation_plant_n_distinct"),
    ]

    operations: ClassVar[list[Operation]] = [
        # Partial losses recorded before the readings were compared with them.
        migrations.RunPython(_request_checks, migrations.RunPython.noop),
    ]
