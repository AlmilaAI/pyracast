from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0016_market_response_changed")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiascollectionjob",
            name="brought_forward",
            field=models.BooleanField(db_default=False, default=False),
        ),
    ]
