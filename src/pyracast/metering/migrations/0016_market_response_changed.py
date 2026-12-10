from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0015_meter_periods")]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="epiascollectionjob",
            name="epiascollectionjob_last_error_chk",
        ),
        migrations.RemoveConstraint(
            model_name="officialschedulejob",
            name="officialschedulejob_last_error_chk",
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="attempt_ended_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="officialschedulejob",
            name="response_changed_at",
            field=models.DateTimeField(null=True),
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
                    ("epias_response_changed", "Market response changed"),
                ],
                default="",
                max_length=40,
            ),
        ),
        migrations.AlterField(
            model_name="officialschedulejob",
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
                    ("epias_response_changed", "Market response changed"),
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
                            "epias_response_changed",
                        ],
                    )
                ),
                name="epiascollectionjob_last_error_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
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
                            "epias_response_changed",
                        ],
                    )
                ),
                name="officialschedulejob_last_error_chk",
            ),
        ),
    ]
