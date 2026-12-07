from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar = [("accounts", "0013_support_reads_by_resource")]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="SupportEditing",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("at", models.DateTimeField()),
                ("editing", models.BooleanField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="editings",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SupportChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("at", models.DateTimeField()),
                ("method", models.CharField(max_length=6)),
                ("resource", models.CharField(max_length=100)),
                ("site_id", models.PositiveBigIntegerField(null=True)),
                ("mark", models.UUIDField()),
                (
                    "visit",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="changes",
                        to="accounts.supportvisit",
                    ),
                ),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(
                        fields=("visit", "mark"), name="supportchange_once_uniq"
                    )
                ],
            },
        ),
        *operations("accounts", "0014_support_editing_and_changes"),
    ]
