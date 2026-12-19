from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("notifications", "0023_plant_notice_authority"),
        ("plants", "0036_shadow_method_issues"),
    ]

    operations: ClassVar[list[Operation]] = [
        *operations("notifications", "0024_no_shadow_delivery_issue"),
    ]
