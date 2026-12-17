from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("hosted_weather", "0015_weather_withdrawals"),
        ("method_forecasts", "0010_retrospective_replacements"),
        ("plants", "0034_production_import_job"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="retrospectiverequest",
            name="withdrawal",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="retrospective_requests",
                to="hosted_weather.hostedrunwithdrawal",
            ),
        ),
        migrations.AddConstraint(
            model_name="retrospectiverequest",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("withdrawal__isnull", True), ("origin", "manual"), _connector="OR"
                ),
                name="retrospectiverequest_withdrawal_origin_chk",
            ),
        ),
    ]
