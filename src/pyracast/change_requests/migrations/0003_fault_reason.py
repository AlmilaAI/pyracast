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
        ("change_requests", "0002_drop_expected_return"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="incidentchange", name="incidentchange_values_chk"),
        migrations.RemoveConstraint(model_name="incidentchange", name="incidentchange_kind_chk"),
        migrations.AlterField(
            model_name="incidentchange",
            name="kind",
            field=models.CharField(blank=True, max_length=20, choices=KINDS),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(action__in=("resolve", "cancel"))
                | models.Q(
                    action__in=("create", "update"), starts_at__isnull=False, kind__in=VALUES
                ),
                name="incidentchange_values_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(kind__in=["", *VALUES]),
                name="incidentchange_kind_chk",
            ),
        ),
    ]
