from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0003_keptpast_finished_at"),
        ("plants", "0005_filed_plan_confirmation"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="SettledTermsMonth",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("month", models.DateField()),
                ("through", models.DateField(null=True)),
                ("different_days", models.PositiveSmallIntegerField(default=0)),
                ("energy_mwh", models.FloatField(default=0)),
                ("added_miss_mwh", models.FloatField(default=0)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        db_index=False,
                        on_delete=django.db.models.deletion.CASCADE,
                        to="plants.plant",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "month"), name="settledtermsmonth_plant_month_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(month__day=1), name="settledtermsmonth_first_day_chk"
                    ),
                ],
            },
        ),
    ]
