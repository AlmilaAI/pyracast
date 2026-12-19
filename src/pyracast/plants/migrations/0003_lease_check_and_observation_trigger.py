from typing import ClassVar

from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast import schema_objects

OPEN = ("pending", "running")
ASSESSMENTS = [
    ("insufficient", "Insufficient"),
    ("provisional", "Provisional"),
    ("evaluated", "Evaluated"),
]


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("connections", "0003_provider_account_and_binding_checks"),
        ("plants", "0002_plant_event_action_and_calibration_error_checks"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddConstraint(
            model_name="calibrationrun",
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
                name="calibrationrun_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="calibrationrun",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", OPEN), ("completed_at__isnull", False), _connector="OR"
                ),
                name="calibrationrun_completed_at_chk",
            ),
        ),
        migrations.AlterField(
            model_name="calibrationrun",
            name="assessment",
            field=models.CharField(blank=True, choices=ASSESSMENTS, default="", max_length=200),
        ),
        migrations.AddConstraint(
            model_name="calibrationrun",
            constraint=models.CheckConstraint(
                condition=models.Q(("assessment__in", ["", *(value for value, _ in ASSESSMENTS)])),
                name="calibrationrun_assessment_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="plant",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("automatic_calibration_enabled", True),
                        ("automatic_calibration_enabled_by__isnull", False),
                        ("next_calibration_check_at__isnull", False),
                    ),
                    models.Q(
                        ("automatic_calibration_enabled", False),
                        ("automatic_calibration_enabled_by__isnull", True),
                        ("next_calibration_check_at__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="plant_automation_chk",
            ),
        ),
        *schema_objects.operations("plants", "0003_lease_check_and_observation_trigger"),
    ]
