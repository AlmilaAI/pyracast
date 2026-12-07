from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("plants", "0012_published_series")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="methodissue",
            name="origin",
            field=models.CharField(
                choices=[("live", "Live"), ("retrospective", "Retrospective")],
                default="live",
                max_length=13,
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(origin__in=["live", "retrospective"]),
                name="methodissue_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(origin="live")
                | models.Q(issued_at__gte=models.F("cutoff_at"), status="issued"),
                name="methodissue_retrospective_chk",
            ),
        ),
    ]
