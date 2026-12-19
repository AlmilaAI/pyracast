from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("method_forecasts", "0011_retrospective_withdrawal_authority"),
        ("plants", "0036_shadow_method_issues"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="methodslotjob",
            name="methodslotjob_status_chk",
        ),
        migrations.RemoveConstraint(
            model_name="methodslotjob",
            name="methodslotjob_phase_chk",
        ),
        migrations.AlterField(
            model_name="methodslotjob",
            name="phase",
            field=models.CharField(
                choices=[("window", "Window"), ("catch_up", "Catch-up"), ("shadow", "Shadow")],
                default="window",
                max_length=8,
            ),
        ),
        migrations.AlterField(
            model_name="methodslotjob",
            name="status",
            field=models.CharField(
                choices=[
                    ("pending", "Pending"),
                    ("running", "Running"),
                    ("retry", "Retry"),
                    ("succeeded", "Succeeded"),
                    ("no_new_run", "No new run"),
                    ("failed", "Failed"),
                    ("stale", "Stale"),
                ],
                default="pending",
                max_length=10,
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "status__in",
                        [
                            "pending",
                            "running",
                            "retry",
                            "succeeded",
                            "no_new_run",
                            "failed",
                            "stale",
                        ],
                    )
                ),
                name="methodslotjob_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodslotjob",
            constraint=models.CheckConstraint(
                condition=models.Q(("phase__in", ["window", "catch_up", "shadow"])),
                name="methodslotjob_phase_chk",
            ),
        ),
    ]
