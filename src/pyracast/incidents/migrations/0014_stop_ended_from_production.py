from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("incidents", "0013_expected_return_on"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="plantincident",
            name="ended_from_production",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddField(
            model_name="plantincident",
            name="production_check_due_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AlterField(
            model_name="plantincident",
            name="updated_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="incidentrevision",
            name="actor",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AlterField(
            model_name="openlossanswer",
            name="actor",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ended_from_production", False),
                    models.Q(("effect", "plant_stopped"), ("ends_at__isnull", False)),
                    _connector="OR",
                ),
                name="plantincident_ended_from_production_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plantincident",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("production_check_due_at__isnull", True),
                    models.Q(
                        ("cancelled_at__isnull", True),
                        ("effect", "plant_stopped"),
                        ("ends_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plantincident_production_check_chk",
            ),
        ),
    ]
