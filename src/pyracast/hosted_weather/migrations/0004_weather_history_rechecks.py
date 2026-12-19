from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.db import RenameInPlace, RenameModelWithGeneratedNames

GENERATED_CONSTRAINTS = (
    "pkey",
    "id_not_null",
    "latitude_not_null",
    "longitude_not_null",
    "mode_not_null",
    "model_not_null",
    "kind_not_null",
    "first_hour_not_null",
    "recorded_at_not_null",
)


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0003_weather_history"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="weatherhistoryload",
            name="no_data_count",
            field=models.PositiveSmallIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="weatherhistoryload",
            name="next_trial_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="weatherhistoryload",
            constraint=models.CheckConstraint(
                condition=models.Q(no_data_count__range=(0, 19), next_trial_at__isnull=True)
                | models.Q(no_data_count=20, next_trial_at__isnull=False),
                name="weatherhistoryload_trial_chk",
            ),
        ),
        RenameModelWithGeneratedNames(
            old_name="HostedRunAbsence",
            new_name="HostedRunRecheck",
            generated=GENERATED_CONSTRAINTS,
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_key_uniq",
            models.UniqueConstraint(
                fields=("latitude", "longitude", "mode", "model", "kind", "first_hour"),
                name="hostedrunrecheck_key_uniq",
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_kind_chk",
            models.CheckConstraint(
                condition=models.Q(kind="single_run"), name="hostedrunrecheck_kind_chk"
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_mode_chk",
            models.CheckConstraint(
                condition=models.Q(mode__in=["paid", "free"]), name="hostedrunrecheck_mode_chk"
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_model_chk",
            models.CheckConstraint(
                condition=models.Q(
                    model__in=[
                        "icon_global",
                        "ecmwf_ifs025",
                        "ecmwf_aifs025_single",
                        "gfs_global",
                    ]
                ),
                name="hostedrunrecheck_model_chk",
            ),
        ),
        RenameInPlace(
            "HostedRunRecheck",
            "hostedrunabsence_point_chk",
            models.CheckConstraint(
                condition=models.Q(latitude__range=(-90, 90), longitude__range=(-180, 180)),
                name="hostedrunrecheck_point_chk",
            ),
        ),
    ]
