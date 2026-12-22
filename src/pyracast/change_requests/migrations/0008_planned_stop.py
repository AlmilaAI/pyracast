from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0007_incident_change_expected_return_on"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="incidentchange",
            name="incidentchange_values_chk",
        ),
        migrations.RemoveConstraint(
            model_name="incidentchange",
            name="incidentchange_kind_chk",
        ),
        migrations.AlterField(
            model_name="incidentchange",
            name="kind",
            field=models.CharField(
                blank=True,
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
                        models.Q(
                            models.Q(("title", ""), _negated=True),
                            models.Q(("effect", "plant_stopped"), ("ends_at__isnull", False)),
                            _connector="OR",
                        ),
                    ),
                    _connector="OR",
                ),
                name="incidentchange_values_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="incidentchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "kind__in",
                        [
                            "",
                            "inverter",
                            "panels",
                            "maintenance",
                            "grid",
                            "price",
                            "other",
                            "multiple",
                        ],
                    )
                ),
                name="incidentchange_kind_chk",
            ),
        ),
    ]
