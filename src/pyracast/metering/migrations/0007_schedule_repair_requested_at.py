from typing import Any, ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [("metering", "0006_official_schedule_unit_not_listed")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.AddField(
            model_name="officialschedulejob",
            name="repair_requested_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RunSQL(
            """
            UPDATE metering_officialschedulejob
            SET repair_requested_at = statement_timestamp()
            WHERE repair_requested AND status IN ('pending', 'running', 'superseded')
            """,
            reverse_sql="""
            UPDATE metering_officialschedulejob
            SET repair_requested = true
            WHERE repair_requested_at IS NOT NULL
            """,
        ),
        migrations.RemoveField(model_name="officialschedulejob", name="repair_requested"),
    ]
