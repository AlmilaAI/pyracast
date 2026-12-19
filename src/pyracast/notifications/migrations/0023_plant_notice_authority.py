from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

NOTICES = ("plant_approved", "plant_rejected", "plant_suspended", "plant_purge_warning")
OPEN = ("pending", "retry", "sending")


UNLINKED = models.Q(
    recipient_user__isnull=True,
    audit_event__isnull=True,
    tenant_id__isnull=True,
    plant__isnull=True,
)
BOUND = models.Q(
    recipient_user__isnull=False, audit_event__isnull=False, tenant_id__isnull=False
) & ~models.Q(recipient="")
SCRUBBED = UNLINKED & models.Q(recipient="", finished_at__isnull=False) & ~models.Q(status__in=OPEN)


class Migration(migrations.Migration):
    retired_data: ClassVar[bool] = True
    dependencies: ClassVar = [
        ("notifications", "0022_restored_delivery_and_mail"),
        ("plants", "0034_production_import_job"),
        ("regions", "0013_region_purge_not_before"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.AddField(
            model_name="outboundmail",
            name="audit_event",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="regions.auditevent"
            ),
        ),
        migrations.AddField(
            model_name="outboundmail",
            name="plant",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to="plants.plant"
            ),
        ),
        migrations.AddField(
            model_name="outboundmail",
            name="recipient_user",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
            ),
        ),
        migrations.AddField(
            model_name="outboundmail",
            name="tenant_id",
            field=models.PositiveBigIntegerField(null=True),
        ),
        migrations.AlterField(
            model_name="outboundmail",
            name="recipient",
            field=models.EmailField(blank=True, default="", max_length=320),
        ),
        migrations.AddConstraint(
            model_name="outboundmail",
            constraint=models.CheckConstraint(
                condition=(~models.Q(kind__in=NOTICES) & UNLINKED & ~models.Q(recipient=""))
                | (models.Q(kind__in=NOTICES) & models.Q(context={}) & (BOUND | SCRUBBED)),
                name="outboundmail_plant_notice_chk",
            ),
        ),
    ]
