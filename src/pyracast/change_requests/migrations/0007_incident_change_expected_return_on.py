from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0006_production_change_item_decimal_energy"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="incidentchange",
            name="expected_return_on",
            field=models.DateField(null=True),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_return_on__isnull", True),
                    models.Q(
                        ("action__in", ("create", "update")),
                        ("effect__in", ("stations_out", "reduced_capacity")),
                        ("ends_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_expected_return_chk",
            ),
        ),
    ]
