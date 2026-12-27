from typing import Any, ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [("metering", "0003_system_plan_basis")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="marketaccount",
            name="history_paused_until",
            field=models.DateTimeField(null=True),
        ),
    ]
