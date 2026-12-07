from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("incidents", "0007_declared_panel_capacity")]
    operations: ClassVar[list[Operation]] = [
        migrations.RemoveField(model_name="outagecandidateevidence", name="shadow_eligible"),
        migrations.AddField(
            model_name="outagecandidate",
            name="retired_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="outagecandidate",
            constraint=models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True) | models.Q(review_status="pending"),
                name="outagecandidate_retired_chk",
            ),
        ),
    ]
