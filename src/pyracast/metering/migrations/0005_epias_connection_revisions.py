from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("metering", "0004_schema_naming_convention"),
        ("plants", "0005_calibration_preparation_due_at"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="EpiasConnectionRevision",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("revision", models.PositiveIntegerField()),
                ("provider_plant_id", models.PositiveBigIntegerField()),
                ("eic", models.CharField(max_length=100)),
                ("connected_at", models.DateTimeField()),
                (
                    "connection",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        to="metering.epiasconnection",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("connection", "revision"),
                        name="epiasconnectionrevision_connection_revision_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("revision__gte", 1)),
                        name="epiasconnectionrevision_revision_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("provider_plant_id__gte", 1)),
                        name="epiasconnectionrevision_provider_plant_id_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("eic", ""), _negated=True),
                        name="epiasconnectionrevision_eic_chk",
                    ),
                ],
            },
        ),
        migrations.RemoveConstraint(
            model_name="epiascollectionjob",
            name="epiascollectionjob_last_error_chk",
        ),
        migrations.AlterField(
            model_name="epiascollectionjob",
            name="last_error",
            field=models.CharField(
                blank=True,
                choices=[
                    ("retry_window_expired", "Retry window expired"),
                    ("attempts_exhausted", "Attempts exhausted"),
                    ("epias_provider_failure", "Epias provider failure"),
                    ("epias_credentials_missing", "EPIAS credentials missing"),
                    ("epias_credentials_rejected", "EPIAS credentials rejected"),
                    ("unpublished_data", "Unpublished data"),
                    ("partial_data", "Partial data"),
                ],
                default="",
                max_length=40,
            ),
        ),
        migrations.AddConstraint(
            model_name="epiascollectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "last_error__in",
                        [
                            "",
                            "retry_window_expired",
                            "attempts_exhausted",
                            "epias_provider_failure",
                            "epias_credentials_missing",
                            "epias_credentials_rejected",
                            "unpublished_data",
                            "partial_data",
                        ],
                    )
                ),
                name="epiascollectionjob_last_error_chk",
            ),
        ),
    ]
