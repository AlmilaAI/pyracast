import uuid
from typing import Any

import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models


def _move_recipients(apps: Any, schema_editor: Any) -> None:
    db = schema_editor.connection.alias
    OutreachMail = apps.get_model("outreach", "OutreachMail")
    OutreachRecipient = apps.get_model("outreach", "OutreachRecipient")
    MailRefusal = apps.get_model("outreach", "MailRefusal")

    seen_tenant: set[tuple[uuid.UUID, int]] = set()
    seen_firm: set[tuple[uuid.UUID, str]] = set()
    all_submissions: set[uuid.UUID] = set()
    recipient_by_mail: dict[int, int] = {}

    mails = list(OutreachMail.objects.using(db).order_by("pk"))
    for mail in mails:
        all_submissions.add(mail.submission)
    for mail in mails:
        recipient = OutreachRecipient.objects.using(db).create(
            mail_id=mail.pk,
            role="to",
            contact_id=mail.contact_id,
            member_id=mail.member_id,
            name=mail.recipient_name,
            address=mail.address.strip().lower(),
        )
        recipient_by_mail[mail.pk] = recipient.pk
        if mail.copy_of_id is not None:
            continue
        if mail.tenant_id is not None:
            key = (mail.submission, mail.tenant_id)
            if key in seen_tenant:
                mail.submission = _fresh_submission(mail.submission, mail.pk, all_submissions)
                mail.save(using=db, update_fields=["submission"])
            seen_tenant.add((mail.submission, mail.tenant_id))
        elif not mail.of_workspace:
            firm_key = (mail.submission, mail.firm_name)
            if firm_key in seen_firm:
                mail.submission = _fresh_submission(mail.submission, mail.pk, all_submissions)
                mail.save(using=db, update_fields=["submission"])
            seen_firm.add((mail.submission, mail.firm_name))

    for refusal in MailRefusal.objects.using(db).order_by("pk"):
        refusal.recipient_id = recipient_by_mail[refusal.mail_id]
        refusal.save(using=db, update_fields=["recipient"])


def _fresh_submission(base: uuid.UUID, mail_pk: int, taken: set[uuid.UUID]) -> uuid.UUID:
    attempt = 0
    while True:
        suffix = f"mail-{mail_pk}" if attempt == 0 else f"mail-{mail_pk}-{attempt}"
        candidate = uuid.uuid5(base, suffix)
        if candidate not in taken:
            taken.add(candidate)
            return candidate
        attempt += 1


class Migration(migrations.Migration):
    dependencies = (
        ("outreach", "0007_last_mail_day"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    )

    operations = (
        migrations.CreateModel(
            name="OutreachRecipient",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "role",
                    models.CharField(
                        choices=[("to", "To"), ("cc", "Cc"), ("bcc", "Bcc")], max_length=3
                    ),
                ),
                ("name", models.CharField(blank=True, default="", max_length=301)),
                ("address", models.EmailField(max_length=254)),
                (
                    "contact",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="outreach.contact",
                    ),
                ),
                (
                    "mail",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="recipients",
                        to="outreach.outreachmail",
                    ),
                ),
                (
                    "member",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
            options={"ordering": ("pk",)},
        ),
        migrations.AddConstraint(
            model_name="outreachrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(("role__in", ["to", "cc", "bcc"])),
                name="outreachrecipient_role_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachrecipient",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("contact__isnull", True), ("member__isnull", True), _connector="OR"
                ),
                name="outreachrecipient_source_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachrecipient",
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower("address"),
                models.F("mail"),
                name="outreachrecipient_mail_address_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="outreachrecipient",
            index=models.Index(
                django.db.models.functions.text.Lower("address"),
                name="outreachrecipient_address_idx",
            ),
        ),
        migrations.AddField(
            model_name="outreachmail",
            name="held_back_detail",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="recipient",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="refusals",
                to="outreach.outreachrecipient",
            ),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="withdrawal_note",
            field=models.CharField(blank=True, db_default="", default="", max_length=300),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="withdrawn_at",
            field=models.DateTimeField(null=True),
        ),
        migrations.AddField(
            model_name="mailrefusal",
            name="withdrawn_by",
            field=models.ForeignKey(
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="+",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.AddConstraint(
            model_name="mailrefusal",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("withdrawal_note", ""),
                    ("withdrawn_at__isnull", True),
                    ("withdrawn_by__isnull", True),
                )
                | (
                    models.Q(("withdrawn_at__isnull", False), ("withdrawn_by__isnull", False))
                    & models.Q(("withdrawal_note", ""), _negated=True)
                ),
                name="mailrefusal_withdrawn_chk",
            ),
        ),
        migrations.RemoveConstraint(
            model_name="contact",
            name="contact_reason_chk",
        ),
        migrations.AlterField(
            model_name="contact",
            name="name",
            field=models.CharField(blank=True, default="", max_length=120),
        ),
        migrations.AlterField(
            model_name="contact",
            name="reason",
            field=models.CharField(
                blank=True,
                choices=[("asked", "Asked"), ("general_address", "General Address")],
                default="",
                max_length=15,
            ),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__in", ["", "asked", "general_address"])),
                name="contact_reason_chk",
            ),
        ),
        migrations.RunPython(_move_recipients, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="mailrefusal",
            name="recipient",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.PROTECT,
                related_name="refusals",
                to="outreach.outreachrecipient",
            ),
        ),
        migrations.RemoveField(
            model_name="mailrefusal",
            name="mail",
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_recipient_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_submission_address_uniq",
        ),
        migrations.RemoveField(
            model_name="outreachmail",
            name="address",
        ),
        migrations.RemoveField(
            model_name="outreachmail",
            name="contact",
        ),
        migrations.RemoveField(
            model_name="outreachmail",
            name="member",
        ),
        migrations.RemoveField(
            model_name="outreachmail",
            name="recipient_name",
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.UniqueConstraint(
                condition=models.Q(("copy_of__isnull", True), ("tenant__isnull", False)),
                fields=("submission", "tenant"),
                name="outreachmail_submission_tenant_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.UniqueConstraint(
                condition=models.Q(("copy_of__isnull", True), ("of_workspace", False)),
                fields=("submission", "firm_name"),
                name="outreachmail_submission_firm_uniq",
            ),
        ),
    )
