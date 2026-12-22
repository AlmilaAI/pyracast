from typing import ClassVar

from django.contrib.postgres.constraints import ExclusionConstraint
from django.contrib.postgres.fields import RangeBoundary
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.plants.models import TsTzRange


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0014_stop_ended_from_production"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="plantincident",
            name="plantincident_kind_chk",
        ),
        migrations.RemoveConstraint(
            model_name="plantincident",
            name="plantincident_plant_interval_excl",
        ),
        migrations.AddField(
            model_name="plantincident",
            name="planned",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AlterField(
            model_name="plantincident",
            name="kind",
            field=models.CharField(
                choices=[
                    ("inverter", "Inverter"),
                    ("panels", "Panels"),
                    ("maintenance", "Maintenance"),
                    ("grid", "Grid"),
                    ("price", "Price"),
                    ("other", "Other"),
                    ("multiple", "Multiple"),
                ],
                max_length=20,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=ExclusionConstraint(
                condition=models.Q(
                    ("cancelled_at__isnull", True), ("effect__in", ("plant_stopped", "unknown"))
                ),
                expressions=(
                    ("plant", "="),
                    ("planned", "="),
                    (TsTzRange("starts_at", "ends_at", RangeBoundary()), "&&"),
                ),
                name="plantincident_plant_interval_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("planned", False),
                    models.Q(("effect", "plant_stopped"), ("ends_at__isnull", False)),
                    _connector="OR",
                ),
                name="plantincident_planned_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        ["inverter", "panels", "maintenance", "grid", "price", "other", "multiple"],
                    )
                ),
                name="plantincident_kind_chk",
            ),
        ),
    ]
