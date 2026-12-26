from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0001_initial"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="WeatherNextBox",
            fields=[
                ("starts_at", models.DateTimeField(primary_key=True, serialize=False)),
                ("published_at", models.DateTimeField()),
                ("first_seen_at", models.DateTimeField()),
                ("downloaded_bytes", models.PositiveBigIntegerField()),
                ("content", models.BinaryField()),
            ],
        ),
        migrations.RemoveConstraint(
            model_name="centrerun",
            name="centrerun_run_uniq",
        ),
        migrations.AddField(
            model_name="centrerun",
            name="part",
            field=models.PositiveIntegerField(default=0, db_default=0),
        ),
        migrations.AddConstraint(
            model_name="centrerun",
            constraint=models.UniqueConstraint(
                fields=("source", "starts_at", "part"), name="centrerun_run_uniq"
            ),
        ),
    ]
