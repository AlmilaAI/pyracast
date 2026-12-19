from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("metering", "0014_plan_link_continuity"),
        ("incidents", "0008_outage_candidate_retirement"),
        ("plants", "0025_configuration_binding_label"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiasconnectionrevision",
            name="meter_period_start",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="epiasconnectionrevision",
            name="meter_period_start",
            field=models.PositiveIntegerField(),
        ),
        migrations.AddConstraint(
            model_name="epiasconnectionrevision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    meter_period_start__gte=1, meter_period_start__lte=models.F("revision")
                ),
                name="epiasconnectionrevision_meter_period_start_chk",
            ),
        ),
        *schema_objects.operations("metering", "0015_meter_periods"),
    ]
