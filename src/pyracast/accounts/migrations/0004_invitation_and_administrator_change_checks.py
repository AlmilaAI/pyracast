from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

ADMIN = "admin"


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("accounts", "0003_workspace_invitation_role"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="workspaceinvitation",
            name="revoked_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddConstraint(
            model_name="workspaceadminchange",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("administrator", models.F("previous_administrator")), _negated=True
                ),
                name="workspaceadminchange_administrator_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("revoked_at__isnull", True),
                    models.Q(
                        ("accepted_at__isnull", True),
                        ("expires_at__lte", models.F("revoked_at")),
                    ),
                    _connector="OR",
                ),
                name="workspaceinvitation_revoked_at_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.UniqueConstraint(
                condition=models.Q(("accepted_at__isnull", True), ("revoked_at__isnull", True)),
                fields=("tenant", "email"),
                name="workspaceinvitation_tenant_email_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="workspaceinvitation",
            constraint=models.UniqueConstraint(
                condition=models.Q(
                    ("accepted_at__isnull", True), ("revoked_at__isnull", True), ("role", ADMIN)
                ),
                fields=("tenant",),
                name="workspaceinvitation_tenant_administrator_uniq",
            ),
        ),
    ]
