from typing import ClassVar

import django.db.models.deletion
from django.apps.registry import Apps
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.operations.base import Operation
from django.db.models.functions import Coalesce
from django.utils import timezone

NOTICES = ("plant_approved", "plant_rejected", "plant_suspended", "plant_purge_warning")
OPEN = ("pending", "retry", "sending")


def scrub_unverifiable_notices(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    mail = apps.get_model("notifications", "OutboundMail")
    notices = mail._default_manager.using(schema_editor.connection.alias).filter(kind__in=NOTICES)
    now = timezone.now()
    notices.filter(status="sending", transmit_started_at__isnull=False).update(
        status="uncertain",
        last_error="interrupted_send",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
    )
    notices.filter(status__in=OPEN).update(
        status="skipped",
        last_error="subject_unavailable",
        finished_at=now,
        lease_token=None,
        lease_expires_at=None,
    )
    notices.update(
        recipient="",
        context={},
        lease_token=None,
        lease_expires_at=None,
        finished_at=Coalesce("finished_at", now),
    )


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
    dependencies: ClassVar = [
        ("notifications", "0022_restored_delivery_and_mail"),
        ("plants", "0034_production_import_job"),
        ("regions", "0013_region_purge_not_before"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.RunPython(scrub_unverifiable_notices, migrations.RunPython.noop),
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
