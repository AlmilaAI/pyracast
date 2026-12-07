from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.db import JsonType


class Migration(migrations.Migration):
    dependencies: ClassVar = [("plants", "0019_declaration")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="methodissue",
            name="stages",
            field=models.JSONField(
                null=True,
                db_comment="Hourly mean MW at each step of an issued day. Null when unrecorded.",
            ),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(stages__isnull=True)
                | (
                    models.Q(status="issued")
                    & models.Q(models.lookups.Exact(JsonType("stages"), "object"))
                ),
                name="methodissue_stages_chk",
            ),
        ),
    ]
