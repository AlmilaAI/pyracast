from typing import ClassVar

import django.db.models.deletion
import django.utils.timezone
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("plants", "0011_shadow_forecast_issues"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="MethodSlotJob",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("slot_at", models.DateTimeField()),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("pending", "Pending"),
                            ("running", "Running"),
                            ("retry", "Retry"),
                            ("succeeded", "Succeeded"),
                            ("failed", "Failed"),
                            ("stale", "Stale"),
                        ],
                        default="pending",
                        max_length=10,
                    ),
                ),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("available_at", models.DateTimeField()),
                ("last_error", models.CharField(blank=True, default="", max_length=100)),
                ("created_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("finished_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(fields=["status", "available_at"], name="methodslotjob_due_idx")
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("plant", "slot_at"), name="methodslotjob_plant_slot_uniq"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "status__in",
                                ["pending", "running", "retry", "succeeded", "failed", "stale"],
                            )
                        ),
                        name="methodslotjob_status_chk",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(
                                ("lease_expires_at__isnull", False),
                                ("lease_token__isnull", False),
                                ("status__in", ["running"]),
                            ),
                            models.Q(
                                ("lease_expires_at__isnull", True),
                                ("lease_token__isnull", True),
                                models.Q(("status__in", ["running"]), _negated=True),
                            ),
                            _connector="OR",
                        ),
                        name="methodslotjob_lease_chk",
                    ),
                ],
            },
        ),
    ]
