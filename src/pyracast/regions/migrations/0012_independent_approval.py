from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("forecasts", "0011_outage_dispatch_phase"),
        ("regions", "0011_plant_review_names"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="region",
            name="approved_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="region",
            name="approved_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RemoveConstraint(
            model_name="region",
            name="region_status_approved_binding_chk",
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=~models.Q(status="approved")
                | models.Q(approved_revision__isnull=False, approved_at__isnull=False),
                name="region_status_approved_revision_chk",
            ),
        ),
    ]
