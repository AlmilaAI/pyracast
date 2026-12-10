from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

STATUSES = (
    ("pending", "Pending"),
    ("available", "Evidence available"),
    ("reference_unverified", "Outage reference unverified"),
    ("missing_reference", "Selected outage reference unavailable"),
    ("missing_production", "Measured production unavailable"),
    ("recorded_outage", "Recorded outage"),
    ("missing_weather", "Snow and frost conditions unavailable"),
    ("insufficient_support", "Insufficient comparable intervals"),
    ("unsupported_configuration", "Technical details unavailable"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0009_outage_effect"),
        ("metering", "0016_market_response_changed"),
        ("plants", "0026_capacity_row_station_count"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="outagedetectionscan",
            name="outagedetectionscan_data_status_chk",
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="scanned_from",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="restart_owed_from",
            field=models.DateField(null=True),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="restart_owed_configuration",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="plants.plantconfiguration",
            ),
        ),
        migrations.AddField(
            model_name="outagedetectionscan",
            name="restart_owed_meter",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.CASCADE,
                related_name="+",
                to="metering.epiasconnectionrevision",
            ),
        ),
        migrations.AlterField(
            model_name="outagedetectionscan",
            name="data_status",
            field=models.CharField(choices=STATUSES, default="pending", max_length=30),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(data_status__in=[value for value, _ in STATUSES]),
                name="outagedetectionscan_data_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    restart_owed_from__isnull=True,
                    restart_owed_configuration__isnull=True,
                    restart_owed_meter__isnull=True,
                )
                | models.Q(
                    restart_owed_from__isnull=False, restart_owed_configuration__isnull=False
                ),
                name="outagedetectionscan_restart_owed_chk",
            ),
        ),
    ]
