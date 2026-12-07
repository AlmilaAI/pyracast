from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0009_official_schedule_source_periods")]
    operations: ClassVar = [
        migrations.AddField(
            model_name="officialschedulejob",
            name="automatic_returns",
            field=models.PositiveSmallIntegerField(default=0),
        ),
    ]
