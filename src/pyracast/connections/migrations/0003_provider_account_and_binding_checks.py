from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

MAX_DAILY_QUOTA = 10


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("connections", "0002_initial"),
        ("regions", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddConstraint(
            model_name="provideraccount",
            constraint=models.CheckConstraint(
                condition=models.Q(("daily_quota__gte", 1), ("daily_quota__lte", MAX_DAILY_QUOTA)),
                name="provideraccount_daily_quota_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="provideraccount",
            constraint=models.CheckConstraint(
                condition=models.Q(("credential_revision__gte", 1)),
                name="provideraccount_credential_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="provideraccount",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("authentication_failed_revision__isnull", True),
                    models.Q(
                        ("authentication_failed_revision__gte", 1),
                        ("authentication_failed_revision__lte", models.F("credential_revision")),
                    ),
                    _connector="OR",
                ),
                name="provideraccount_authentication_failed_revision_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="sitebinding",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("validated_at__isnull", True),
                        ("validated_credential_revision__isnull", True),
                    ),
                    models.Q(
                        ("validated_at__isnull", False),
                        ("validated_credential_revision__gte", 1),
                        ("validated_credential_revision__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="sitebinding_validated_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="sitebinding",
            constraint=models.UniqueConstraint(
                fields=("region", "region_revision"),
                name="sitebinding_region_region_revision_uniq",
            ),
        ),
    ]
