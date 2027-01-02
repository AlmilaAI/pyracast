from typing import ClassVar

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [("market_rules", "0004_grid_fees")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="DollarRate",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("day", models.DateField(unique=True)),
                ("buying", models.DecimalField(decimal_places=6, max_digits=10, null=True)),
                ("bulletin", models.CharField(max_length=12, null=True)),
                ("read_at", models.DateTimeField()),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("bulletin__isnull", True), ("buying__isnull", True)),
                            models.Q(
                                ("bulletin__isnull", False),
                                ("bulletin__regex", "^[0-9]{4}/[0-9]{1,3}$"),
                                ("buying__gt", 0),
                                ("buying__isnull", False),
                                ("buying__lt", 10000),
                            ),
                            _connector="OR",
                        ),
                        name="dollarrate_bulletin_chk",
                    )
                ]
            },
        ),
    ]
