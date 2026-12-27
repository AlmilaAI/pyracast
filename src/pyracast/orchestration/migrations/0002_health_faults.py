from typing import ClassVar

import django.db.models.deletion
import django.db.models.lookups
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.db


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("notifications", "0002_forecast_recipient_preferences"),
        ("orchestration", "0001_initial"),
        ("regions", "0001_initial"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="StatementTotals",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("taken_at", models.DateTimeField()),
                ("seconds", models.JSONField()),
                ("heavy_share", models.FloatField(null=True)),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("pk", 1)), name="statementtotals_singleton_chk"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            django.db.models.lookups.Exact(
                                pyracast.db.JsonType("seconds"), "object"
                            ),
                            models.Q(
                                pyracast.db.JsonPathExists(
                                    "seconds", models.Value('$.* ? (@.type() != "number")')
                                ),
                                _negated=True,
                            ),
                        ),
                        name="statementtotals_seconds_chk",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="HealthFault",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("key", models.CharField(max_length=60)),
                ("detail", models.CharField(blank=True, default="", max_length=40)),
                ("began_at", models.DateTimeField()),
                ("ended_at", models.DateTimeField(null=True)),
                ("began_notice", models.PositiveBigIntegerField(null=True)),
                ("told_at", models.DateTimeField(null=True)),
                ("ended_notice", models.PositiveBigIntegerField(null=True)),
                ("end_told_at", models.DateTimeField(null=True)),
                (
                    "delivery",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
                        to="notifications.notificationdelivery",
                    ),
                ),
                (
                    "region",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.CASCADE, to="regions.region"
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        condition=models.Q(("ended_at__isnull", True)),
                        fields=("key", "region", "detail"),
                        name="healthfault_one_open_uniq",
                        nulls_distinct=False,
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(("delivery__isnull", False)),
                        fields=("key", "delivery"),
                        name="healthfault_event_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("delivery__isnull", True), ("ended_at__isnull", True)),
                            ("ended_at__gte", models.F("began_at")),
                            _connector="OR",
                        ),
                        name="healthfault_end_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("told_at__isnull", True),
                            ("began_notice__isnull", False),
                            _connector="OR",
                        ),
                        name="healthfault_told_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("ended_notice__isnull", True),
                                models.Q(
                                    ("began_notice__isnull", False), ("ended_at__isnull", False)
                                ),
                                _connector="OR",
                            ),
                            models.Q(
                                ("end_told_at__isnull", True),
                                ("ended_notice__isnull", False),
                                _connector="OR",
                            ),
                        ),
                        name="healthfault_end_told_chk",
                    ),
                ],
            },
        ),
    ]
