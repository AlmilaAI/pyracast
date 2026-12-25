from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = []

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="CentreRun",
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
                ("day", models.DateField()),
                (
                    "gap",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("late", "Late"),
                            ("missing", "Missing"),
                            ("unreadable", "Unreadable"),
                        ],
                        default="",
                        max_length=10,
                    ),
                ),
                (
                    "road",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("google", "GOOGLE"),
                            ("aws", "AWS"),
                            ("azure", "AZURE"),
                            ("paid", "PAID"),
                            ("dwd", "DWD"),
                        ],
                        default="",
                        max_length=6,
                    ),
                ),
                ("published_at", models.DateTimeField(null=True)),
                ("first_seen_at", models.DateTimeField(null=True)),
                ("read_at", models.DateTimeField()),
                ("seconds", models.FloatField(default=0)),
                ("downloaded_bytes", models.PositiveBigIntegerField(default=0)),
                ("layout", models.JSONField(default=dict)),
                ("sha256", models.CharField(blank=True, default="", max_length=64)),
                ("content", models.BinaryField(null=True)),
            ],
            options={
                "indexes": [
                    models.Index(fields=["source", "day"], name="centrerun_source_day_idx")
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("source", "starts_at"), name="centrerun_run_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("source__in", [1, 2, 3, 4, 5])),
                        name="centrerun_source_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("gap__in", ["", "late", "missing", "unreadable"])),
                        name="centrerun_gap_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("road__in", ["", "google", "aws", "azure", "paid", "dwd"])
                        ),
                        name="centrerun_road_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("content__isnull", False),
                                ("first_seen_at__isnull", False),
                                ("gap", ""),
                                ("published_at__isnull", False),
                                ("sha256__regex", "^[0-9a-f]{64}$"),
                                models.Q(("road", ""), _negated=True),
                            ),
                            models.Q(
                                models.Q(("gap", ""), _negated=True),
                                ("content__isnull", True),
                                ("road", ""),
                                ("sha256", ""),
                            ),
                            _connector="OR",
                        ),
                        name="centrerun_values_chk",
                    ),
                ],
            },
        ),
    ]
