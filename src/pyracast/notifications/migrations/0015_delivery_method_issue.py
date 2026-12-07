from typing import ClassVar

import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    dependencies: ClassVar = [
        ("connections", "0005_provider_account_key_fingerprint"),
        ("forecasts", "0008_shadow_forecast_dispatch_phase"),
        ("notifications", "0014_passkey_mail_kinds"),
        ("plants", "0012_published_series"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="method_issue",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.methodissue"
            ),
        ),
        migrations.AddConstraint(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("snapshot__isnull", True), ("method_issue__isnull", True), _connector="OR"
                ),
                name="notificationdelivery_one_forecast_source_chk",
            ),
        ),
    ]
