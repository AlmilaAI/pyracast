from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects

IMPORT = "historical_import"


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("connections", "0003_provider_account_and_binding_checks"),
        ("forecasts", "0002_collection_endpoint_and_request_purpose_checks"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RemoveConstraint(
            model_name="collectionjob",
            name="unique_collection_slot",
        ),
        migrations.AddConstraint(
            model_name="collectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["running"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["running"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="collectionjob_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="collectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("endpoint", IMPORT), ("reference_import__isnull", False)),
                    models.Q(
                        models.Q(("endpoint", IMPORT), _negated=True),
                        ("reference_import__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="collectionjob_reference_import_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="collectionjob",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("reference_import__isnull", True), ("status", "succeeded"), _connector="OR"
                ),
                name="collectionjob_import_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="collectionjob",
            constraint=models.UniqueConstraint(
                condition=models.Q(("endpoint__in", ("forecasts", "estimated_actuals"))),
                fields=("binding", "endpoint", "scheduled_slot"),
                name="collectionjob_binding_endpoint_scheduled_slot_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="referencecapacitynormalization",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("factor", models.F("target_capacity_kw") / models.F("source_capacity_kw"))
                ),
                name="referencecapacitynormalization_factor_chk",
            ),
        ),
        *schema_objects.operations("forecasts", "0003_lease_import_and_archive_checks"),
    ]
