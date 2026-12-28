from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0003_fault_reason"),
        ("incidents", "0005_fault_reason"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="incidentchange",
            name="incidentchange_effect_chk",
        ),
        migrations.RemoveConstraint(
            model_name="incidentchange",
            name="incidentchange_effect_shape_chk",
        ),
        migrations.AddField(
            model_name="incidentchange",
            name="grid_limit_mw",
            field=models.FloatField(null=True),
        ),
        migrations.AlterField(
            model_name="incidentchange",
            name="effect",
            field=models.CharField(
                blank=True,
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
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "effect__in",
                        [
                            "",
                            "plant_stopped",
                            "stations_out",
                            "reduced_capacity",
                            "grid_limit",
                            "unknown",
                        ],
                    )
                ),
                name="incidentchange_effect_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("action__in", ("resolve", "cancel")),
                        ("available_dc_mw__isnull", True),
                        ("effect", ""),
                        ("grid_limit_mw__isnull", True),
                        ("stations_out", []),
                    ),
                    models.Q(
                        ("action__in", ("create", "update")),
                        models.Q(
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
                    ),
                    _connector="OR",
                ),
                name="incidentchange_effect_shape_chk",
            ),
        ),
    ]
