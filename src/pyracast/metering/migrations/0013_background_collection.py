from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation


def classify_open_jobs(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    jobs = apps.get_model("metering", "EpiasCollectionJob")._default_manager.using(
        schema_editor.connection.alias
    )
    jobs.filter(status__in=("pending", "running"), retry_until__isnull=True).update(background=True)


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0012_production_admission")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="epiascollectionjob",
            name="dispatched_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="epiascollectionjob",
            name="background",
            field=models.BooleanField(default=False),
        ),
        migrations.RunPython(classify_open_jobs, migrations.RunPython.noop),
    ]
