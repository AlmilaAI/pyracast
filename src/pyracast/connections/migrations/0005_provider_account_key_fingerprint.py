from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("connections", "0004_schema_naming_convention")]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="provideraccount",
            name="api_key_fingerprint",
            field=models.CharField(editable=False, max_length=64, null=True),
        ),
        migrations.AddField(
            model_name="provideraccount",
            name="revalidation_due_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="provideraccount",
            constraint=models.UniqueConstraint(
                fields=("api_key_fingerprint",), name="provideraccount_api_key_fingerprint_uniq"
            ),
        ),
    ]
