from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0005_fault_reason"),
        ("plants", "0003_plant_stop_judgement_dispatched_at"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="plantincident",
            name="plantincident_effect_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantincident",
            name="plantincident_effect_shape_chk",
        ),
        migrations.AddField(
            model_name="plantincident",
            name="grid_limit_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AlterField(
            model_name="plantincident",
            name="effect",
            field=models.CharField(
                choices=[
                    ("plant_stopped", "Plant stopped"),
                    ("stations_out", "Inverter stations out"),
                    ("reduced_capacity", "Less panel capacity in service"),
                    ("grid_limit", "Grid limit"),
                    ("unknown", "Effect unknown"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "effect__in",
                        [
                            "plant_stopped",
                            "stations_out",
                            "reduced_capacity",
                            "grid_limit",
                            "unknown",
                        ],
                    )
                ),
                name="plantincident_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        models.Q(("stations_out", [])),
                        models.Q(("available_dc_mw__isnull", True)),
                        ("effect", "grid_limit"),
                        ("grid_limit_mw__gte", 0),
                        ("grid_limit_mw__isnull", False),
                        ("grid_limit_mw__lt", float("inf")),
                        ("kind__in", ("grid", "fault", "maintenance")),
                    ),
                    models.Q(
                        ("grid_limit_mw__isnull", True),
                        models.Q(
                            models.Q(
                                ("effect", "stations_out"),
                                models.Q(("stations_out", []), _negated=True),
                                ("available_dc_mw__isnull", True),
                            ),
                            models.Q(
                                models.Q(("stations_out", [])),
                                ("available_dc_mw__gt", 0),
                                ("available_dc_mw__isnull", False),
                                ("available_dc_mw__lt", float("inf")),
                                ("effect", "reduced_capacity"),
                            ),
                            models.Q(
                                models.Q(("stations_out", [])),
                                models.Q(("available_dc_mw__isnull", True)),
                                ("effect__in", ("plant_stopped", "unknown")),
                            ),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="plantincident_effect_shape_chk",
            ),
        ),
    ]
