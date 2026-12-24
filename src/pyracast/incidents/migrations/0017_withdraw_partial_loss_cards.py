from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar[list[tuple[str, str]]] = [("incidents", "0016_stop_decision")]

    operations: ClassVar[list[Operation]] = []
