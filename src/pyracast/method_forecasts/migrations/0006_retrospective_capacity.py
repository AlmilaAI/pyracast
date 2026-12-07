from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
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
        migrations.RunSQL(
            [
                """UPDATE method_forecasts_retrospectiverequest AS request
                 SET capacity_id = capacity.id
                 FROM plants_plantmethodfacts AS facts JOIN plants_plantcapacity AS capacity
                   ON capacity.plant_id = facts.plant_id AND capacity.revision = facts.revision
                 WHERE facts.id = request.facts_id""",
                "SET CONSTRAINTS ALL IMMEDIATE",
            ],
            migrations.RunSQL.noop,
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
