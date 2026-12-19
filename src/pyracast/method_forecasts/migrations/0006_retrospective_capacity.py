from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("method_forecasts", "0005_outage_shadow_sample"),
        ("incidents", "0007_declared_panel_capacity"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="retrospectiverequest",
            name="capacity",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        migrations.AlterField(
            model_name="retrospectiverequest",
            name="capacity",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantcapacity"
            ),
        ),
        *operations("method_forecasts", "0006_retrospective_capacity"),
    ]
