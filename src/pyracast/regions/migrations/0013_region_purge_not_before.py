from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("regions", "0012_independent_approval"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="region",
            name="purge_not_before",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=models.Q(purge_not_before__isnull=True)
                | models.Q(deleted_at__isnull=False),
                name="region_purge_not_before_chk",
            ),
        ),
    ]
