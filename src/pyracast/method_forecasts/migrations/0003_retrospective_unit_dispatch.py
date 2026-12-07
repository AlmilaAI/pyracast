from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("method_forecasts", "0002_retrospective_values"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="retrospectiveunit",
            name="dispatched_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="retrospectiveunit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("dispatched_at__isnull", True),
                    models.Q(("status", "done"), _negated=True),
                    _connector="OR",
                ),
                name="retrospectiveunit_dispatch_chk",
            ),
        ),
    ]
