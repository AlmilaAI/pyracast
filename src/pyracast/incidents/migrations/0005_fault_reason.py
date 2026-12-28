from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

KINDS = (
    ("fault", "Fault"),
    ("inverter", "Inverter"),
    ("panels", "Panels"),
    ("maintenance", "Maintenance"),
    ("grid", "Grid"),
    ("price", "Price"),
    ("other", "Other"),
    ("multiple", "Multiple"),
)
VALUES = [value for value, _label in KINDS]


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0004_drop_expected_return"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="plantincident", name="plantincident_kind_chk"),
        migrations.AlterField(
            model_name="plantincident",
            name="kind",
            field=models.CharField(max_length=20, choices=KINDS),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(kind__in=VALUES),
                name="plantincident_kind_chk",
            ),
        ),
    ]
