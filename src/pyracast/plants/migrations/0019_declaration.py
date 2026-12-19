from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

DECLARATIONS = ("plantsubmission", "plantconfiguration")


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("plants", "0018_capacity_only_in_list"),
        ("regions", "0012_independent_approval"),
    ]
    operations: ClassVar[list[Operation]] = [
        *(
            migrations.AddField(
                model_name=model,
                name="production_start",
                field=models.DateField("Production start date", null=True),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AddField(
                model_name=model,
                name="eic",
                field=models.CharField("EIC code", max_length=16, blank=True),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AddField(
                model_name="plantmethodfacts", name=coordinate, field=models.FloatField(null=True)
            )
            for coordinate in ("latitude", "longitude")
        ),
        *(
            migrations.AlterField(
                model_name=model,
                name="production_start",
                field=models.DateField("Production start date"),
            )
            for model in DECLARATIONS
        ),
        *(
            migrations.AlterField(
                model_name="plantmethodfacts", name=coordinate, field=models.FloatField()
            )
            for coordinate in ("latitude", "longitude")
        ),
        *(
            migrations.RemoveConstraint(model_name=model, name=f"{model}_{constraint}_chk")
            for model in DECLARATIONS
            for constraint in (
                "angles",
                "surface_tilt_degrees",
                "surface_azimuth_degrees",
                "mounting_type",
            )
        ),
        *(
            migrations.RemoveField(model_name=model, name=field)
            for model in DECLARATIONS
            for field in ("surface_tilt_degrees", "surface_azimuth_degrees")
        ),
        migrations.AlterField(
            model_name="plantsubmission",
            name="mounting_type",
            field=models.CharField(
                choices=[("fixed", "Fixed"), ("tracking", "Single-axis tracking")], max_length=10
            ),
        ),
        migrations.AlterField(
            model_name="plantconfiguration",
            name="mounting_type",
            field=models.CharField(
                "Mounting",
                choices=[("fixed", "Fixed"), ("tracking", "Single-axis tracking")],
                max_length=10,
            ),
        ),
        *(
            migrations.AddConstraint(
                model_name=model,
                constraint=models.CheckConstraint(
                    condition=models.Q(mounting_type__in=["fixed", "tracking"]),
                    name=f"{model}_mounting_type_chk",
                ),
            )
            for model in DECLARATIONS
        ),
    ]
