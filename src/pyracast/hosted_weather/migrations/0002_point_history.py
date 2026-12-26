from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0001_initial"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="weatherreceipt",
            name="request_points",
            field=models.JSONField(null=True),
        ),
        migrations.AddConstraint(
            model_name="weatherreceipt",
            constraint=models.UniqueConstraint(
                fields=("purpose",),
                condition=models.Q(request_points__isnull=False, possible_transmission=True),
                name="weatherreceipt_sent_points_uniq",
            ),
        ),
    ]
