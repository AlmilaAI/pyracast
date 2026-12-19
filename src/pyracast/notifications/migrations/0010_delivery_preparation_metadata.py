from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

KINDS = ("current", "saved_complete", "saved_partial", "unavailable")
# Deliveries read per round trip: a rendered message can hold a whole workbook.


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("connections", "0004_schema_naming_convention"),
        ("forecasts", "0006_collection_outcomes_and_ledger_status"),
        ("notifications", "0009_purge_warning_mail"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="forecast_complete",
            field=models.BooleanField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="forecast_kind",
            field=models.CharField(
                blank=True,
                choices=[
                    ("current", "Current forecast"),
                    ("saved_complete", "Saved complete forecast"),
                    ("saved_partial", "Saved partial forecast"),
                    ("unavailable", "Unavailable"),
                ],
                default="",
                max_length=14,
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="prepared_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_prepared_kind_chk",
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(("forecast_kind__in", ["", *KINDS])),
                name="notificationdelivery_forecast_kind_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("forecast_complete__isnull", True),
                        ("forecast_kind", ""),
                        ("prepared_at__isnull", True),
                    ),
                    models.Q(
                        models.Q(("forecast_kind", ""), _negated=True),
                        ("prepared_at__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="notificationdelivery_prepared_at_chk",
            ),
        ),
    ]
