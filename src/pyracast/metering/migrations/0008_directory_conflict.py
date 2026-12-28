from typing import Any, ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        ("metering", "0007_schedule_repair_requested_at"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="DirectoryConflict",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("is_connection", models.BooleanField()),
                ("target_id", models.PositiveBigIntegerField()),
                ("version", models.JSONField()),
                ("passes", models.PositiveSmallIntegerField(default=0)),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("is_connection", "target_id", "version"),
                        name="directoryconflict_identity_uniq",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("passes__lte", 2)), name="directoryconflict_passes_chk"
                    ),
                ],
            },
        ),
    ]
