from typing import Any, ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor
from django.db.migrations.state import StateApps
from django.db.models.functions import Lower

SOURCES = (
    ("link", "Link"),
    ("typed", "Typed"),
    ("reply", "Reply"),
    ("phone", "Phone"),
    ("told", "Told"),
    ("register", "Register"),
)


def copy_from_the_mail(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """A refusal keeps its own address and firm from now on."""
    recipients = apps.get_model("outreach", "OutreachRecipient").objects.using(
        schema_editor.connection.alias
    )
    of_the_refusal = recipients.filter(pk=models.OuterRef("recipient_id"))
    refusals = apps.get_model("outreach", "MailRefusal").objects.using(
        schema_editor.connection.alias
    )
    refusals.update(
        address=models.Subquery(of_the_refusal.values(key=Lower("address"))),
        firm_name=models.Subquery(of_the_refusal.values("mail__firm_name")),
    )


HELD_BACK = (
    ("stopped", "Stopped"),
    ("refused", "Refused"),
    ("not_of_the_firm", "Not Of The Firm"),
    ("plant_gone", "Plant Gone"),
    ("sender_incomplete", "Sender Incomplete"),
    ("not_connected", "Not Connected"),
    ("credential_refused", "Credential Refused"),
    ("address_rejected", "Address Rejected"),
    ("daily_limit", "Daily Limit"),
    ("not_sent", "Not Sent"),
    ("day_over", "Day Over"),
    ("restored", "Restored"),
    ("offer_expired", "Offer Expired"),
    ("offer_answered", "Offer Answered"),
    ("days_deleted", "Days Deleted"),
    ("no_refusal_link", "No Refusal Link"),
)


def name_as_before(apps: StateApps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    """Going back fails on a refusal that answers no mail rather than lose it."""
    refusals = apps.get_model("outreach", "MailRefusal").objects.using(
        schema_editor.connection.alias
    )
    refusals.filter(source="typed").update(source="link")
    refusals.filter(source__in=("reply", "phone")).update(source="told")
    mails = apps.get_model("outreach", "OutreachMail").objects.using(schema_editor.connection.alias)
    mails.filter(held_back="no_refusal_link").update(held_back="not_sent")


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
            name="address",
            field=models.EmailField(db_default="", max_length=254),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="firm_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="note",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="revision",
            field=models.PositiveIntegerField(db_default=1, default=1),
        ),
        migrations.RemoveConstraint(model_name="outreachmail", name="outreachmail_held_back_chk"),
        migrations.AlterField(
            model_name="outreachmail",
            name="held_back",
            field=models.CharField(blank=True, choices=HELD_BACK, default="", max_length=18),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(held_back__in=["", *(value for value, _ in HELD_BACK)]),
                name="outreachmail_held_back_chk",
            ),
        ),
        migrations.RunPython(copy_from_the_mail, migrations.RunPython.noop),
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
                condition=~models.Q(address=""), name="mailrefusal_address_chk"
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
        migrations.RunPython(migrations.RunPython.noop, name_as_before),
    ]
