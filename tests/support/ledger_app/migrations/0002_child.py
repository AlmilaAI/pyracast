from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("ledger_app", "0001_parent")]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Child",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                (
                    "parent",
                    models.ForeignKey(on_delete=models.CASCADE, to="ledger_app.parent"),
                ),
            ],
        ),
    ]
