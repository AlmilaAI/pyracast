from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("accounts", "0014_support_editing_and_changes"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="ServiceCursor",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("scope", models.CharField(max_length=64)),
                ("workspace_id", models.PositiveBigIntegerField(default=0)),
                ("last_workspace_id", models.PositiveBigIntegerField(default=0)),
                ("last_item_id", models.PositiveBigIntegerField(default=0)),
                ("ordinary_claims", models.PositiveBigIntegerField(default=0)),
                ("internal_claims", models.PositiveBigIntegerField(default=0)),
                ("updated_at", models.DateTimeField()),
            ],
        ),
        migrations.AddField(
            model_name="tenant",
            name="designation_revision",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
        migrations.AddField(
            model_name="tenant",
            name="is_internal",
            field=models.BooleanField(db_default=False, default=False),
        ),
        migrations.AddConstraint(
            model_name="tenant",
            constraint=models.CheckConstraint(
                condition=models.Q(("designation_revision__gte", 1)),
                name="tenant_designation_rev_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="servicecursor",
            constraint=models.UniqueConstraint(
                fields=("scope", "workspace_id"), name="servicecursor_scope_ws_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="servicecursor",
            constraint=models.CheckConstraint(
                condition=models.Q(("scope", ""), _negated=True), name="servicecursor_scope_chk"
            ),
        ),
    ]
