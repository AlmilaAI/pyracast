from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

COPY_LOCATION = """
UPDATE plants_plantconfiguration AS configuration
SET region_revision = binding.region_revision,
    latitude = binding.latitude,
    longitude = binding.longitude,
    timezone = binding.timezone
FROM connections_sitebinding AS binding
WHERE configuration.binding_id = binding.id
"""


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("plants", "0015_production_plans"),
        ("regions", "0012_independent_approval"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantconfiguration",
            name="region_revision",
            field=models.PositiveIntegerField("Location revision", null=True),
        ),
        migrations.AddField(
            model_name="plantconfiguration",
            name="latitude",
            field=models.FloatField("Latitude", null=True),
        ),
        migrations.AddField(
            model_name="plantconfiguration",
            name="longitude",
            field=models.FloatField("Longitude", null=True),
        ),
        migrations.AddField(
            model_name="plantconfiguration",
            name="timezone",
            field=models.CharField("Time zone", max_length=100, null=True),
        ),
        migrations.RunSQL([COPY_LOCATION, "SET CONSTRAINTS ALL IMMEDIATE"], migrations.RunSQL.noop),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="region_revision",
            field=models.PositiveIntegerField("Location revision"),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="latitude",
            field=models.FloatField("Latitude"),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="longitude",
            field=models.FloatField("Longitude"),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="timezone",
            field=models.CharField("Time zone", max_length=100),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(latitude__gte=-90, latitude__lte=90),
                name="plantconfiguration_latitude_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantconfiguration",
            constraint=models.CheckConstraint(
                condition=models.Q(longitude__gte=-180, longitude__lte=180),
                name="plantconfiguration_longitude_chk",
            ),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="binding",
            field=models.ForeignKey(
                "connections.SiteBinding", null=True, on_delete=django.db.models.deletion.PROTECT
            ),
        ),
    ]
