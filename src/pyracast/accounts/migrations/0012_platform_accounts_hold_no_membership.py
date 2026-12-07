from typing import ClassVar

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation

from pyracast.schema_objects import operations


def refuse_platform_memberships(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    membership = apps.get_model("accounts", "Membership")
    conflicts = list(
        membership._default_manager.using(schema_editor.connection.alias)
        .filter(models.Q(user__is_staff=True) | models.Q(user__is_superuser=True))
        .order_by("user_id", "tenant_id")
        .values_list("user_id", "tenant_id", "role")
    )
    if conflicts:
        details = ", ".join(
            f"account {user_id} in workspace {tenant_id} ({role})"
            for user_id, tenant_id, role in conflicts
        )
        raise RuntimeError(
            f"Platform accounts hold workspace memberships: {details}. "
            "Remove these memberships before this release."
        )


class Migration(migrations.Migration):
    dependencies: ClassVar = [("accounts", "0011_support_screens")]
    operations: ClassVar[list[Operation]] = [
        *operations("accounts", "0012_platform_accounts_hold_no_membership"),
        migrations.RunPython(refuse_platform_memberships, migrations.RunPython.noop),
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
