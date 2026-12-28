from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("weather_centres", "0003_centrerun_valid_day_uniq"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="CentreRunState",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "source",
                    models.PositiveSmallIntegerField(
                        choices=[
                            (1, "ENSEMBLE"),
                            (2, "MET_OFFICE"),
                            (3, "CLOUD_LAYERS"),
                            (4, "ICON"),
                            (5, "WEATHERNEXT"),
                        ]
                    ),
                ),
                ("starts_at", models.DateTimeField()),
                ("next_ask_at", models.DateTimeField(null=True)),
                ("dispatched_at", models.DateTimeField(null=True)),
                ("last_asked_at", models.DateTimeField(null=True)),
                ("broken_answers", models.PositiveIntegerField(db_default=0, default=0)),
                ("last_error", models.CharField(blank=True, default="", max_length=64)),
                ("first_seen_at", models.DateTimeField(null=True)),
                ("held_at", models.DateTimeField(null=True)),
                ("road_waits", models.JSONField(default=dict)),
                ("point_refusals", models.JSONField(default=dict)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("source", "starts_at"), name="centrerunstate_run_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(source__in=[1, 2, 3, 4, 5]),
                        name="centrerunstate_source_chk",
                    ),
                ],
            },
        ),
    ]
