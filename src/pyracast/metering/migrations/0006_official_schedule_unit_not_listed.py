from typing import Any, ClassVar

from django.db import migrations, models

ERROR_CHOICES = (
    ("capacity_refused", "Exceeds plant capacity"),
    ("retry_window_expired", "Retry window expired"),
    ("attempts_exhausted", "Attempts exhausted"),
    ("epias_provider_failure", "Epias provider failure"),
    ("epias_credentials_missing", "EPIAS credentials missing"),
    ("epias_credentials_rejected", "EPIAS credentials rejected"),
    ("unpublished_data", "Unpublished data"),
    ("partial_data", "Partial data"),
    ("epias_response_changed", "Market response changed"),
    ("unit_not_listed", "Unit absent from catalogue"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        ("metering", "0005_system_marginal_price"),
        ("plants", "0003_plant_stop_judgement_dispatched_at"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(
            model_name="officialschedulejob",
            name="officialschedulejob_last_error_chk",
        ),
        migrations.AlterField(
            model_name="officialschedulejob",
            name="last_error",
            field=models.CharField(blank=True, choices=ERROR_CHOICES, default="", max_length=40),
        ),
        migrations.AddConstraint(
            model_name="officialschedulejob",
            constraint=models.CheckConstraint(
                condition=models.Q(last_error__in=("", *(value for value, _ in ERROR_CHOICES))),
                name="officialschedulejob_last_error_chk",
            ),
        ),
    ]
