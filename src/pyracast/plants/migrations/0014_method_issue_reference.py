from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("plants", "0013_method_issue_origin")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="methodissue",
            name="reference_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AlterField(
            model_name="methodissue",
            name="reference_at",
            field=models.DateTimeField(),
        ),
        migrations.AddConstraint(
            model_name="methodissue",
            constraint=models.CheckConstraint(
                condition=models.Q(reference_at__lte=models.F("slot_at")),
                name="methodissue_reference_chk",
            ),
        ),
        migrations.AddIndex(
            model_name="methodissue",
            index=models.Index(fields=("plant", "reference_at"), name="methodissue_reference_idx"),
        ),
    ]
