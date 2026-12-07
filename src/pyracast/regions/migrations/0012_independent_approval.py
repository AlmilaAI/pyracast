from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.db import fire_deferred_checks


def backfill_approval(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    with schema_editor.connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE regions_region AS region
            SET approved_revision = binding.region_revision,
                approved_at = (
                    SELECT job.scheduled_for FROM forecasts_collectionjob AS job
                    WHERE job.binding_id = binding.id AND job.endpoint = 'forecasts'
                    ORDER BY job.created_at, job.id LIMIT 1
                )
            FROM connections_sitebinding AS binding
            WHERE region.approved_binding_id = binding.id
            """
        )
        cursor.execute(
            """
            SELECT id, name FROM regions_region
            WHERE approved_binding_id IS NOT NULL AND approved_at IS NULL
            ORDER BY id LIMIT 1
            """
        )
        missing = cursor.fetchone()
    if missing is not None:
        region_id, name = missing
        raise ValueError(
            f"Region {region_id} ({name!r}) has no forecasts job for its approved site."
        )
    fire_deferred_checks(schema_editor)


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("forecasts", "0011_outage_dispatch_phase"),
        ("regions", "0011_plant_review_names"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="region",
            name="approved_revision",
            field=models.PositiveIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="region",
            name="approved_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.RunPython(backfill_approval, migrations.RunPython.noop),
        migrations.RemoveConstraint(
            model_name="region",
            name="region_status_approved_binding_chk",
        ),
        migrations.AddConstraint(
            model_name="region",
            constraint=models.CheckConstraint(
                condition=~models.Q(status="approved")
                | models.Q(approved_revision__isnull=False, approved_at__isnull=False),
                name="region_status_approved_revision_chk",
            ),
        ),
    ]
