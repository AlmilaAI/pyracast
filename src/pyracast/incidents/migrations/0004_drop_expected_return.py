from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0003_check_open_partial_losses"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="plantincident", name="plantincident_expected_return_chk"
        ),
        migrations.RemoveField(model_name="plantincident", name="expected_return_on"),
    ]
