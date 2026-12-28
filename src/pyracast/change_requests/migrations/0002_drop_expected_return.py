from typing import ClassVar

from django.db import migrations
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("change_requests", "0001_initial"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="incidentchange", name="incidentchange_expected_return_chk"
        ),
        migrations.RemoveField(model_name="incidentchange", name="expected_return_on"),
    ]
