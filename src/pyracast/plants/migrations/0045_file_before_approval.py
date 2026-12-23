from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("plants", "0044_read_a_file_again"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="productionimportjob",
            name="configuration",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="plants.plantconfiguration",
            ),
        ),
        migrations.AddConstraint(
            model_name="productionimportjob",
            constraint=models.CheckConstraint(
                condition=models.Q(configuration__isnull=False)
                | ~models.Q(status__in=("writing", "succeeded")),
                name="productionimportjob_conf_chk",
            ),
        ),
    ]
