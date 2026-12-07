from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

COPY_REVISION = """
UPDATE notifications_notificationdelivery AS delivery
SET region_revision = binding.region_revision
FROM connections_sitebinding AS binding
WHERE delivery.binding_id = binding.id
"""

RESTORE_BINDING = """
UPDATE notifications_notificationdelivery AS delivery
SET binding_id = binding.id
FROM notifications_reminderschedule AS schedule
JOIN connections_sitebinding AS binding ON binding.region_id = schedule.region_id
WHERE delivery.schedule_id = schedule.id AND delivery.region_revision = binding.region_revision
"""


def refuse_cross_region_delivery(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            SELECT delivery.id, region.id, region.name, binding.region_id
            FROM notifications_notificationdelivery AS delivery
            JOIN notifications_reminderschedule AS schedule ON schedule.id = delivery.schedule_id
            JOIN regions_region AS region ON region.id = schedule.region_id
            JOIN connections_sitebinding AS binding ON binding.id = delivery.binding_id
            WHERE region.id <> binding.region_id
            ORDER BY delivery.id LIMIT 1
            """
        )
        mismatch = cursor.fetchone()
    if mismatch is not None:
        delivery_id, region_id, name, binding_region_id = mismatch
        raise ValueError(
            f"Delivery {delivery_id} for region {region_id} ({name!r}) uses a site "
            f"from region {binding_region_id}."
        )


class Migration(migrations.Migration):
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
        migrations.RunPython(refuse_cross_region_delivery, migrations.RunPython.noop),
        migrations.RunSQL(
            [COPY_REVISION, "SET CONSTRAINTS ALL IMMEDIATE"],
            [RESTORE_BINDING, "SET CONSTRAINTS ALL IMMEDIATE"],
        ),
        migrations.AlterField(
            model_name="notificationdelivery",
            name="region_revision",
            field=models.PositiveIntegerField("Location revision"),
        ),
        migrations.RemoveField(model_name="notificationdelivery", name="binding"),
    ]
