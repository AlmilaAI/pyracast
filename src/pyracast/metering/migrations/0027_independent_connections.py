from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects


class Migration(migrations.Migration):
    dependencies: ClassVar = [("metering", "0026_market_dispatch_cleanup")]

    operations: ClassVar[list[Operation]] = [
        *schema_objects.operations("metering", "0027_independent_connections"),
        migrations.AddField(
            model_name="plantcodeproposal",
            name="accepted_receipt_digest",
            field=models.BinaryField(max_length=32, null=True),
        ),
        migrations.RemoveConstraint(
            model_name="epiasconnection",
            name="epiasconnection_held_code_uniq",
        ),
    ]
