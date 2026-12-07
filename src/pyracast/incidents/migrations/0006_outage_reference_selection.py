from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("incidents", "0005_outage_detection"),
        ("metering", "0005_epias_connection_revisions"),
        ("plants", "0015_production_plans"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="OutageReferenceDecision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "source",
                    models.CharField(
                        choices=[
                            ("solcast_estimated_actuals", "Solcast estimated actuals"),
                            ("dwd_mtg_open_meteo", "DWD satellite radiation"),
                        ],
                        max_length=30,
                    ),
                ),
                ("decided_at", models.DateTimeField(auto_now_add=True)),
                ("evidence", models.JSONField()),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="outagedetectionscan",
            name="outagedetectionscan_data_status_chk",
        ),
        migrations.AlterField(
            model_name="outagedetectionscan",
            name="data_status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("available", "Evidence available"),
                    ("reference_unverified", "Outage reference unverified"),
                    ("missing_reference", "Selected outage reference unavailable"),
                    ("missing_production", "Measured production unavailable"),
                    ("missing_weather", "Snow and frost conditions unavailable"),
                    ("insufficient_support", "Insufficient comparable intervals"),
                    ("unsupported_configuration", "Technical details unavailable"),
                ],
                default="pending",
                max_length=30,
            ),
        ),
        migrations.AddConstraint(
            model_name="outagedetectionscan",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "data_status__in",
                        [
                            "pending",
                            "available",
                            "reference_unverified",
                            "missing_reference",
                            "missing_production",
                            "missing_weather",
                            "insufficient_support",
                            "unsupported_configuration",
                        ],
                    )
                ),
                name="outagedetectionscan_data_status_chk",
            ),
        ),
        migrations.AddField(
            model_name="outagereferencedecision",
            name="configuration",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT, to="plants.plantconfiguration"
            ),
        ),
        migrations.AddField(
            model_name="outagereferencedecision",
            name="meter_identity",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="metering.epiasconnectionrevision",
            ),
        ),
        migrations.AddConstraint(
            model_name="outagereferencedecision",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("source__in", ["solcast_estimated_actuals", "dwd_mtg_open_meteo"])
                ),
                name="outagereferencedecision_source_chk",
            ),
        ),
        migrations.RunSQL(
            """
            UPDATE incidents_outagedetectionscan
               SET data_status = 'reference_unverified'
             WHERE data_status <> 'unsupported_configuration'
            """,
            """
            UPDATE incidents_outagedetectionscan
               SET data_status = 'pending'
             WHERE data_status = 'reference_unverified'
            """,
        ),
    ]
