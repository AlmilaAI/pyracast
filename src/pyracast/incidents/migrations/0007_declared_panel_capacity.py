from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("incidents", "0006_outage_reference_selection"),
        ("plants", "0017_plant_capacity"),
    ]
    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident", name="declared_dc_mw", field=models.FloatField(null=True)
        ),
        migrations.AlterField(
            model_name="plantincident", name="declared_dc_mw", field=models.FloatField()
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(declared_dc_mw__gt=0, declared_dc_mw__lt=float("inf")),
                name="plantincident_declared_dc_mw_chk",
            ),
        ),
    ]
