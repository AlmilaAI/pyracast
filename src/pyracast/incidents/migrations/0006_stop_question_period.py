from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0005_fault_reason"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AlterField(
            model_name="stopdecision",
            name="verdict",
            field=models.CharField(
                choices=[
                    ("asked", "Asked"),
                    ("recorded", "A record or plan covers it"),
                    ("answered", "A person refused it before"),
                    ("open_question", "Another card asks already"),
                    ("price", "The market price was zero"),
                    ("shared_meter", "A battery or another source feeds the meter"),
                    ("older", "Outside the question period"),
                    ("light_missing", "Not proven: too few satellites"),
                    ("light_disputed", "Not proven: the satellites disagree"),
                    ("clock_doubted", "Not proven: the readings are shifted"),
                ],
                max_length=16,
            ),
        ),
    ]
