from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("connections", "0005_provider_account_key_fingerprint"),
        ("plants", "0024_plan_link_continuity"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="plantconfiguration",
            name="binding",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to="connections.sitebinding",
                verbose_name="Provider connection",
            ),
        ),
    ]
