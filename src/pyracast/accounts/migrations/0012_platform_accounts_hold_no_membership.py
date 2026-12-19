from typing import ClassVar

from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [("accounts", "0011_support_screens")]
    operations: ClassVar[list[Operation]] = [
        *operations("accounts", "0012_platform_accounts_hold_no_membership"),
        migrations.AlterField(
            model_name="supportvisit",
            name="closing",
            field=models.CharField(
                choices=[
                    ("left", "Left"),
                    ("expired", "Expired"),
                    ("replaced", "Replaced"),
                    ("signed_out", "Signed out"),
                    ("revoked", "Rights lost"),
                ],
                max_length=10,
                null=True,
            ),
        ),
        migrations.RemoveConstraint(
            model_name="supportvisit",
            name="supportvisit_closing_reason_chk",
        ),
        migrations.AddConstraint(
            model_name="supportvisit",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    closing__in=["left", "expired", "replaced", "signed_out", "revoked"]
                ),
                name="supportvisit_closing_reason_chk",
            ),
        ),
    ]
