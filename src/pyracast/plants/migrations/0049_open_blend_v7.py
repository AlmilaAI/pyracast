from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0048_drop_calibration"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="methodissue", name="methodissue_version_chk"),
        migrations.AlterField(
            model_name="methodissue",
            name="version",
            field=models.CharField(max_length=30),
        ),
    ]
