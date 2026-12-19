from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("notifications", "0015_delivery_method_issue"),
        ("plants", "0016_configuration_location"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="region_revision",
            field=models.PositiveIntegerField("Location revision", null=True),
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="binding",
            field=models.ForeignKey(
                "connections.SiteBinding", null=True, on_delete=django.db.models.deletion.PROTECT
            ),
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="region_revision",
            field=models.PositiveIntegerField("Location revision"),
        ),
        migrations.RemoveField(model_name="notificationdelivery", name="binding"),
    ]
