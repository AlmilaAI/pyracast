from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0025_configuration_binding_label"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantcapacityrow",
            name="inverter_station_count",
            field=models.PositiveSmallIntegerField(null=True),
        ),
        migrations.AddConstraint(
            model_name="plantcapacityrow",
            constraint=models.CheckConstraint(
                condition=models.Q(inverter_station_count__isnull=True)
                | models.Q(inverter_station_count__gte=1, inverter_station_count__lte=100),
                name="plantcapacityrow_inverter_station_count_chk",
            ),
        ),
    ]
