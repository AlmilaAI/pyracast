from typing import ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("accounts", "0015_workspace_designation_and_service_cursors"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="Contact",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("firm_name", models.CharField(blank=True, default="", max_length=120)),
                ("name", models.CharField(max_length=120)),
                ("address", models.EmailField(max_length=254)),
                (
                    "reason",
                    models.CharField(
                        choices=[("asked", "Asked"), ("general_address", "General Address")],
                        max_length=15,
                    ),
                ),
                ("request", models.CharField(blank=True, default="", max_length=200)),
                ("iys_checked_at", models.DateTimeField(null=True)),
                ("created_at", models.DateTimeField()),
                (
                    "created_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
                (
                    "tenant",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.CASCADE, to="accounts.tenant"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="OutreachMail",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                (
                    "kind",
                    models.CharField(
                        choices=[("own_text", "Own Text")], default="own_text", max_length=8
                    ),
                ),
                ("submission", models.UUIDField()),
                ("of_workspace", models.BooleanField(default=False)),
                ("firm_name", models.CharField(max_length=200)),
                ("recipient_name", models.CharField(max_length=301)),
                ("address", models.EmailField(max_length=254)),
                ("subject", models.CharField(max_length=120)),
                ("message", models.TextField()),
                ("sender_name", models.CharField(blank=True, default="", max_length=80)),
                ("text", models.TextField(blank=True, default="")),
                ("html", models.TextField(blank=True, default="")),
                (
                    "status",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("planned", "Planned"),
                            ("sending", "Sending"),
                            ("sent", "Sent"),
                            ("uncertain", "Uncertain"),
                        ],
                        default="draft",
                        max_length=9,
                    ),
                ),
                (
                    "held_back",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("stopped", "Stopped"),
                            ("refused", "Refused"),
                            ("not_of_the_firm", "Not Of The Firm"),
                            ("sender_incomplete", "Sender Incomplete"),
                            ("not_connected", "Not Connected"),
                            ("credential_refused", "Credential Refused"),
                            ("address_rejected", "Address Rejected"),
                            ("daily_limit", "Daily Limit"),
                            ("not_sent", "Not Sent"),
                            ("day_over", "Day Over"),
                            ("restored", "Restored"),
                        ],
                        default="",
                        max_length=18,
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=1)),
                ("planned_at", models.DateTimeField(null=True)),
                ("published_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("transmit_started_at", models.DateTimeField(null=True)),
                ("finished_at", models.DateTimeField(null=True)),
                ("refusal_token_hash", models.CharField(max_length=64, null=True, unique=True)),
                (
                    "outcome",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("answered", "Answered"),
                            ("not_delivered", "Not Delivered"),
                            ("no_more_mail", "No More Mail"),
                        ],
                        default="",
                        max_length=13,
                    ),
                ),
                ("note", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField()),
                (
                    "author",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "contact",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="outreach.contact",
                    ),
                ),
                (
                    "copy_of",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.CASCADE,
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
                (
                    "tenant",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        to="accounts.tenant",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="MailRefusal",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("address_digest", models.CharField(max_length=64, unique=True)),
                (
                    "source",
                    models.CharField(choices=[("link", "Link"), ("told", "Told")], max_length=4),
                ),
                ("refused_at", models.DateTimeField()),
                (
                    "recorded_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "mail",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to="outreach.outreachmail"
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="SenderDetails",
            fields=[
                (
                    "id",
                    models.PositiveSmallIntegerField(
                        default=1, editable=False, primary_key=True, serialize=False
                    ),
                ),
                ("name", models.CharField(max_length=80)),
                ("phone", models.CharField(max_length=30)),
                ("address", models.CharField(max_length=200)),
                ("registration_number", models.CharField(blank=True, default="", max_length=30)),
                ("iys_registered_on", models.DateField(null=True)),
                ("mailbox_refused_at", models.DateTimeField(null=True)),
                ("daily_limit_at", models.DateTimeField(null=True)),
                ("updated_at", models.DateTimeField()),
                (
                    "updated_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(
                condition=models.Q(("reason__in", ["asked", "general_address"])),
                name="contact_reason_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("firm_name", ""), ("tenant__isnull", False)),
                    models.Q(("tenant__isnull", True), models.Q(("firm_name", ""), _negated=True)),
                    _connector="OR",
                ),
                name="contact_firm_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("reason", "asked"), _negated=True),
                    models.Q(("request", ""), _negated=True),
                    _connector="OR",
                ),
                name="contact_request_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.UniqueConstraint(
                condition=models.Q(("tenant__isnull", False)),
                fields=("tenant", "address"),
                name="contact_tenant_address_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.UniqueConstraint(
                condition=models.Q(("tenant__isnull", True)),
                fields=("firm_name", "address"),
                name="contact_firm_name_address_uniq",
            ),
        ),
        migrations.AddIndex(
            model_name="outreachmail",
            index=models.Index(
                condition=models.Q(("status__in", ("planned", "sending"))),
                fields=["planned_at", "id"],
                name="outreachmail_due_idx",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(("kind__in", ["own_text"])), name="outreachmail_kind_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("status__in", ["draft", "planned", "sending", "sent", "uncertain"])
                ),
                name="outreachmail_status_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "held_back__in",
                        [
                            "",
                            "stopped",
                            "refused",
                            "not_of_the_firm",
                            "sender_incomplete",
                            "not_connected",
                            "credential_refused",
                            "address_rejected",
                            "daily_limit",
                            "not_sent",
                            "day_over",
                            "restored",
                        ],
                    )
                ),
                name="outreachmail_held_back_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("outcome__in", ["", "answered", "not_delivered", "no_more_mail"])
                ),
                name="outreachmail_outcome_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("lease_expires_at__isnull", False),
                        ("lease_token__isnull", False),
                        ("status__in", ["sending", "uncertain"]),
                    ),
                    models.Q(
                        ("lease_expires_at__isnull", True),
                        ("lease_token__isnull", True),
                        models.Q(("status__in", ["sending"]), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="outreachmail_lease_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("planned_at__isnull", True), ("status", "draft")),
                    models.Q(
                        ("planned_at__isnull", False),
                        ("status__in", ("planned", "sending", "sent", "uncertain")),
                        models.Q(("text", ""), _negated=True),
                        models.Q(("html", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="outreachmail_frozen_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("transmit_started_at__isnull", True),
                    ("status__in", ("sending", "sent", "uncertain")),
                    _connector="OR",
                ),
                name="outreachmail_transmit_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("contact__isnull", True), ("member__isnull", True), _connector="OR"
                ),
                name="outreachmail_recipient_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachmail",
            constraint=models.UniqueConstraint(
                condition=models.Q(("copy_of__isnull", True)),
                fields=("submission", "address"),
                name="outreachmail_submission_address_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="mailrefusal",
            constraint=models.CheckConstraint(
                condition=models.Q(("source__in", ["link", "told"])), name="mailrefusal_source_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="senderdetails",
            constraint=models.CheckConstraint(
                condition=models.Q(("pk", 1)), name="senderdetails_id_chk"
            ),
        ),
        migrations.AddConstraint(
            model_name="senderdetails",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("name", ""), _negated=True),
                    models.Q(("phone", ""), _negated=True),
                    models.Q(("address", ""), _negated=True),
                ),
                name="senderdetails_complete_chk",
            ),
        ),
    ]
