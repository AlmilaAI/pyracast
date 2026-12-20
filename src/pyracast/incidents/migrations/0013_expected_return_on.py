from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0012_open_loss_answer"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident",
            name="expected_return_on",
            field=models.DateField(null=True),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("expected_return_on__isnull", True),
                    models.Q(
                        ("cancelled_at__isnull", True),
                        ("effect__in", ("stations_out", "reduced_capacity")),
                        ("ends_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantincident_expected_return_chk",
            ),
        ),
    ]
