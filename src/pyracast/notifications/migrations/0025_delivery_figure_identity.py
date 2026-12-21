from typing import ClassVar

import django.db.models.deletion
from django.contrib.postgres.operations import AddConstraintNotValid, ValidateConstraint
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

from pyracast.db import choices_check, json_shape
from pyracast.notifications.models import ForecastMailUpdateStatus
from pyracast.schema_objects import operations


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("notifications", "0024_no_shadow_delivery_issue"),
        ("plants", "0039_forecast_updates"),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="notificationdelivery",
            name="method_issue_version",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.methodissueversion",
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="today_issue_version",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to="plants.methodissueversion",
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="today_overlay_revision_ids",
            field=models.JSONField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="tomorrow_overlay_revision_ids",
            field=models.JSONField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="today_served_minutes",
            field=models.PositiveSmallIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="tomorrow_served_minutes",
            field=models.PositiveSmallIntegerField(null=True),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="today_update_status",
            field=models.CharField(
                blank=True,
                choices=[("updating", "Updating"), ("failed", "Could not update")],
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="tomorrow_update_status",
            field=models.CharField(
                blank=True,
                choices=[("updating", "Updating"), ("failed", "Could not update")],
                default="",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="notificationdelivery",
            name="forecast_update_waited_at",
            field=models.DateTimeField(null=True),
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=choices_check(
                "today_update_status",
                ForecastMailUpdateStatus,
                name="notificationdelivery_today_update_status_chk",
                blank=True,
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_today_update_status_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=choices_check(
                "tomorrow_update_status",
                ForecastMailUpdateStatus,
                name="notificationdelivery_tomorrow_update_status_chk",
                blank=True,
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_tomorrow_update_status_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(method_issue_version__isnull=True)
                | models.Q(method_issue__isnull=False),
                name="notificationdelivery_method_issue_version_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_method_issue_version_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(today_issue_version__isnull=True)
                | models.Q(today_issue__isnull=False),
                name="notificationdelivery_today_issue_version_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_today_issue_version_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(today_overlay_revision_ids__isnull=True)
                | (
                    models.Q(today_issue__isnull=False)
                    & json_shape("today_overlay_revision_ids", "array")
                ),
                name="notificationdelivery_today_overlay_revs_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_today_overlay_revs_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(tomorrow_overlay_revision_ids__isnull=True)
                | (
                    models.Q(method_issue__isnull=False)
                    & json_shape("tomorrow_overlay_revision_ids", "array")
                ),
                name="notificationdelivery_tomorrow_overlay_revs_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_tomorrow_overlay_revs_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(today_served_minutes__isnull=True)
                | models.Q(today_issue__isnull=False, today_served_minutes__in=(15, 60)),
                name="notificationdelivery_today_served_minutes_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_today_served_minutes_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=models.Q(tomorrow_served_minutes__isnull=True)
                | models.Q(method_issue__isnull=False, tomorrow_served_minutes__in=(15, 60)),
                name="notificationdelivery_tomorrow_served_minutes_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_tomorrow_served_minutes_chk",
        ),
        AddConstraintNotValid(
            model_name="notificationdelivery",
            constraint=models.CheckConstraint(
                condition=(models.Q(today_update_status="") | models.Q(today_issue__isnull=False))
                & (models.Q(tomorrow_update_status="") | models.Q(method_issue__isnull=False)),
                name="notificationdelivery_update_status_requires_issue_chk",
            ),
        ),
        ValidateConstraint(
            model_name="notificationdelivery",
            name="notificationdelivery_update_status_requires_issue_chk",
        ),
        *operations("notifications", "0025_delivery_figure_identity"),
    ]
