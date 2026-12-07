from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("accounts", "0010_support_visits"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="supportread",
            name="supportread_screen_chk",
        ),
        migrations.AlterField(
            model_name="supportread",
            name="screen",
            field=models.CharField(
                choices=[
                    ("portfolio", "Plants and settings"),
                    ("forecast", "Forecast"),
                    ("comparison", "Comparison"),
                    ("production", "Production"),
                    ("outages", "Outages"),
                    ("location", "Location change requests"),
                    ("email", "Forecast email"),
                    ("inbox", "Inbox"),
                    ("members", "Members"),
                    ("trash", "Recycle bin"),
                ],
                max_length=10,
            ),
        ),
        migrations.AddConstraint(
            model_name="supportread",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "screen__in",
                        [
                            "portfolio",
                            "forecast",
                            "comparison",
                            "production",
                            "outages",
                            "location",
                            "email",
                            "inbox",
                            "members",
                            "trash",
                        ],
                    )
                ),
                name="supportread_screen_chk",
            ),
        ),
    ]
