from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Parent",
            fields=[("id", models.BigAutoField(primary_key=True, serialize=False))],
        ),
    ]
