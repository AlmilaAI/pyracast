from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [("accounts", "0012_platform_accounts_hold_no_membership")]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(model_name="supportread", name="supportread_screen_chk"),
        migrations.RemoveConstraint(model_name="supportread", name="supportread_once_uniq"),
        migrations.RenameField(model_name="supportread", old_name="screen", new_name="resource"),
        migrations.AlterField(
            model_name="supportread",
            name="resource",
            field=models.CharField(max_length=100),
        ),
        migrations.AddConstraint(
            model_name="supportread",
            constraint=models.UniqueConstraint(
                fields=("visit", "resource", "site_id"),
                name="supportread_once_uniq",
                nulls_distinct=False,
            ),
        ),
    ]
