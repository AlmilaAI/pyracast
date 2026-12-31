from typing import Any, ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

SOURCES = (
    ("link", "Link"),
    ("reply", "Reply"),
    ("phone", "Phone"),
    ("told", "Told"),
    ("register", "Register"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("outreach", "0005_closed_by_deletion"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveField(model_name="contact", name="iys_checked_at"),
        migrations.RemoveField(model_name="senderdetails", name="iys_registered_on"),
        migrations.AddField(
            model_name="senderdetails",
            name="trade_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
        ),
        migrations.AddField(
            model_name="mailrefusal", name="entered_at", field=models.DateTimeField(null=True)
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="entered_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="register_address",
            field=models.EmailField(blank=True, db_default="", default="", max_length=254),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="register_note",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.AlterField(
            model_name="mailrefusal",
            name="recipient",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="refusals",
                to="outreach.outreachrecipient",
            ),
        ),
        migrations.RemoveConstraint(model_name="mailrefusal", name="mailrefusal_source_chk"),
        migrations.AlterField(
            model_name="mailrefusal",
            name="source",
            field=models.CharField(choices=SOURCES, max_length=8),
        ),
        migrations.AddConstraint(
            model_name="mailrefusal",
            constraint=models.CheckConstraint(
                condition=models.Q(source__in=[value for value, _ in SOURCES]),
                name="mailrefusal_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="mailrefusal",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(source="register", recipient__isnull=True)
                    & ~models.Q(register_address="")
                )
                | (
                    ~models.Q(source="register")
                    & models.Q(recipient__isnull=False, register_address="", register_note="")
                ),
                name="mailrefusal_origin_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="mailrefusal",
            constraint=models.CheckConstraint(
                condition=models.Q(entered_at__isnull=True, entered_by__isnull=True)
                | (
                    models.Q(entered_at__isnull=False, entered_by__isnull=False)
                    & ~models.Q(source="register")
                ),
                name="mailrefusal_entered_chk",
            ),
        ),
    ]
