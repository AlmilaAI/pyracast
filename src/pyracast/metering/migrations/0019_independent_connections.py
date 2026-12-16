from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0018_plant_code_proposal")]

    operations: ClassVar[list[Operation]] = [
        *schema_objects.operations("metering", "0019_independent_connections"),
        migrations.RemoveConstraint(
            model_name="epiasconnection",
            name="epiasconnection_held_code_uniq",
        ),
    ]
