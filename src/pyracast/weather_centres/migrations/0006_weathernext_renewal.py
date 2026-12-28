from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0005_hosted_run_states"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="centrerunstate",
            name="renewal_broken_answers",
            field=models.PositiveIntegerField(db_default=0, default=0),
        ),
        migrations.AddField(
            model_name="centrerunstate",
            name="renewal_next_ask_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.CreateModel(
            name="WeatherNextRenewal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("day", models.DateField()),
                ("published_at", models.DateTimeField()),
                ("first_seen_at", models.DateTimeField()),
                ("versions", models.JSONField()),
                ("content", models.BinaryField()),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("starts_at", "day"), name="weathernextrenewal_start_day_uniq"
                    )
                ],
            },
        ),
    ]
