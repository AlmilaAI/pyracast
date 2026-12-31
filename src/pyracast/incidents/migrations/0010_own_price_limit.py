from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0009_system_price_stops"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="pricestopsetting",
            name="own_limit",
            field=models.DecimalField(decimal_places=2, max_digits=8, null=True),
        ),
        migrations.AddConstraint(
            model_name="pricestopsetting",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("own_limit__isnull", True),
                    models.Q(("automatic", True), ("own_limit__gt", 0)),
                    _connector="OR",
                ),
                name="pricestopsetting_own_limit_chk",
            ),
        ),
    ]
