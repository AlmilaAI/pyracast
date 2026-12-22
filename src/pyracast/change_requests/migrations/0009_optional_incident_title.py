from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0008_planned_stop"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="incidentchange",
            name="incidentchange_values_chk",
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("action__in", ("resolve", "cancel")),
                    models.Q(
                        ("action__in", ("create", "update")),
                        (
                            "kind__in",
                            [
                                "inverter",
                                "panels",
                                "maintenance",
                                "grid",
                                "price",
                                "other",
                                "multiple",
                            ],
                        ),
                        ("starts_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_values_chk",
            ),
        ),
    ]
