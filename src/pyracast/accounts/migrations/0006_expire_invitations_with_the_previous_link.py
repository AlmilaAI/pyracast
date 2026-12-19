from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("accounts", "0005_schema_naming_convention"),
    ]

    operations: ClassVar[list[Operation]] = []
