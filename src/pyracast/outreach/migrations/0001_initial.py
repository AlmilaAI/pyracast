import datetime
from typing import ClassVar

import django.contrib.postgres.constraints
import django.db.models.deletion
import django.db.models.expressions
import django.db.models.functions.comparison
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.outreach.models


class Migration(migrations.Migration):
    initial = True

    dependencies: ClassVar = [
        ("accounts", "0001_initial"),
        ("plants", "0001_initial"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
        migrations.CreateModel(
            name="OfferCounter",
            fields=[
                ("year", models.PositiveSmallIntegerField(primary_key=True, serialize=False)),
                ("last", models.PositiveIntegerField()),
            ],
        ),
        migrations.CreateModel(
            name="Comparison",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("plant_name", models.CharField(max_length=200)),
                ("first_month", models.DateField()),
                ("last_month", models.DateField()),
                ("public", models.BooleanField()),
                ("statement", models.JSONField()),
                ("table", models.BinaryField()),
                ("table_name", models.CharField(max_length=80)),
                ("created_at", models.DateTimeField()),
                (
                    "plant",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.SET_NULL, to="plants.plant"
                    ),
                ),
            ],
        ),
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
                ("source", models.CharField(blank=True, db_default="", default="", max_length=120)),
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
            name="LastMailDay",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("day", models.DateField()),
                ("trial", models.BooleanField()),
                ("set_at", models.DateTimeField()),
                ("told_on", models.DateField(null=True)),
                (
                    "closed_as",
                    models.CharField(
                        blank=True,
                        choices=[
                            ("moved", "Moved"),
                            ("accepted", "Accepted"),
                            ("withdrawn", "Withdrawn"),
                            ("stopped", "Stopped"),
                            ("restored", "Restored"),
                        ],
                        default="",
                        max_length=9,
                    ),
                ),
                ("closed_at", models.DateTimeField(null=True)),
                (
                    "plant",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE, to="plants.plant"
                    ),
                ),
                (
                    "set_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
                (
                    "told_by",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="+",
                        to=settings.AUTH_USER_MODEL,
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Offer",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("year", models.PositiveSmallIntegerField()),
                ("counter", models.PositiveIntegerField()),
                ("typed_firm_key", models.TextField(blank=True, default="")),
                ("plant_name", models.CharField(max_length=200)),
                ("plant_key", models.TextField()),
                ("legal_name", models.CharField(max_length=200)),
                ("net_price", models.DecimalField(decimal_places=2, max_digits=9)),
                ("vat_rate", models.DecimalField(decimal_places=2, max_digits=4)),
                ("total_price", models.DecimalField(decimal_places=2, max_digits=10)),
                ("starts_on", models.DateField()),
                ("ends_on", models.DateField()),
                ("valid_until", models.DateField()),
                ("extended_until", models.DateField(null=True)),
                ("terms_version", models.CharField(max_length=10)),
                ("issued_on", models.DateField(null=True)),
                ("seller_name", models.CharField(blank=True, default="", max_length=80)),
                ("seller_phone", models.CharField(blank=True, default="", max_length=30)),
                ("seller_registration", models.CharField(blank=True, default="", max_length=30)),
                ("seller_mailbox", models.EmailField(blank=True, default="", max_length=254)),
                (
                    "state",
                    models.CharField(
                        choices=[
                            ("draft", "Draft"),
                            ("open", "Open"),
                            ("talking", "Talking"),
                            ("accepted", "Accepted"),
                            ("declined", "Declined"),
                            ("new_terms", "New Terms"),
                            ("undelivered", "Undelivered"),
                        ],
                        default="draft",
                        max_length=11,
                    ),
                ),
                ("accepted_by", models.CharField(blank=True, default="", max_length=120)),
                ("accepted_role", models.CharField(blank=True, default="", max_length=120)),
                ("accepted_on", models.DateField(null=True)),
                ("acceptance", models.CharField(blank=True, default="", max_length=500)),
                ("confirmed_on", models.DateField(null=True)),
                ("ended_on", models.DateField(null=True)),
                (
                    "end_asked_by",
                    models.CharField(blank=True, db_default="", default="", max_length=200),
                ),
                (
                    "plant",
                    models.ForeignKey(
                        null=True, on_delete=django.db.models.deletion.SET_NULL, to="plants.plant"
                    ),
                ),
                (
                    "replaces",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.SET_NULL,
                        related_name="+",
                        to="outreach.offer",
                    ),
                ),
            ],
        ),
        migrations.CreateModel(
            name="Invoice",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("number", models.CharField(max_length=30)),
                ("issued_on", models.DateField()),
                ("due_on", models.DateField()),
                ("order_number", models.CharField(blank=True, default="", max_length=60)),
                ("note", models.TextField(blank=True, default="")),
                ("promised_on", models.DateField(null=True)),
                ("paid_on", models.DateField(null=True)),
                ("cancelled_on", models.DateField(null=True)),
                (
                    "offer",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT,
                        related_name="invoices",
                        to="outreach.offer",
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
                        choices=[
                            ("own_text", "Own Text"),
                            ("comparison", "Comparison"),
                            ("table", "Table"),
                            ("offer", "Offer"),
                            ("reminder", "Reminder"),
                        ],
                        default="own_text",
                        max_length=10,
                    ),
                ),
                ("submission", models.UUIDField()),
                ("of_workspace", models.BooleanField(default=False)),
                ("firm_name", models.CharField(max_length=200)),
                ("recipient_name", models.CharField(max_length=301)),
                ("address", models.EmailField(max_length=254)),
                ("subject", models.CharField(max_length=120)),
                ("message", models.TextField()),
                ("closing", models.CharField(blank=True, default="", max_length=300)),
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
                        ],
                        default="",
                        max_length=18,
                    ),
                ),
                ("revision", models.PositiveIntegerField(default=1)),
                (
                    "opened_digest",
                    models.CharField(blank=True, db_default="", default="", max_length=64),
                ),
                ("planned_at", models.DateTimeField(null=True)),
                ("published_at", models.DateTimeField(null=True)),
                ("attempts", models.PositiveSmallIntegerField(default=0)),
                ("lease_token", models.UUIDField(null=True)),
                ("lease_expires_at", models.DateTimeField(null=True)),
                ("transmit_started_at", models.DateTimeField(null=True)),
                ("message_id", models.CharField(blank=True, default="", max_length=320)),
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
                    "comparison",
                    models.ForeignKey(
                        null=True,
                        on_delete=django.db.models.deletion.PROTECT,
                        to="outreach.comparison",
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
            name="OutreachFile",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("name", models.CharField(max_length=120)),
                ("content", models.BinaryField()),
                (
                    "mail",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="files",
                        to="outreach.outreachmail",
                    ),
                ),
            ],
        ),
        migrations.AddField(
            model_name="offer",
            name="mail",
            field=models.OneToOneField(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="offer",
                to="outreach.outreachmail",
            ),
        ),
        migrations.AddField(
            model_name="offer",
            name="reminder",
            field=models.OneToOneField(
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="reminded_offer",
                to="outreach.outreachmail",
            ),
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
            model_name="comparison",
            constraint=models.CheckConstraint(
                condition=models.Q(("first_month__lte", models.F("last_month"))),
                name="comparison_period_chk",
            ),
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
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("closed_as__in", ["", "moved", "accepted", "withdrawn", "stopped", "restored"])
                ),
                name="lastmailday_closed_as_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.UniqueConstraint(
                condition=models.Q(("closed_as", "")),
                fields=("plant",),
                name="lastmailday_one_open_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("closed_as", ""), ("closed_at__isnull", True)),
                    models.Q(
                        models.Q(("closed_as", ""), _negated=True), ("closed_at__isnull", False)
                    ),
                    _connector="OR",
                ),
                name="lastmailday_closed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="lastmailday",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("told_by__isnull", True), ("told_on__isnull", True)),
                    models.Q(
                        (
                            "day__gte",
                            django.db.models.expressions.CombinedExpression(
                                models.F("told_on"), "+", models.Value(datetime.timedelta(days=7))
                            ),
                        ),
                        ("told_by__isnull", False),
                        ("told_on__isnull", False),
                    ),
                    _connector="OR",
                ),
                name="lastmailday_told_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="invoice",
            constraint=models.UniqueConstraint(
                condition=models.Q(("cancelled_on__isnull", True)),
                fields=("offer",),
                name="invoice_one_valid_uniq",
            ),
        ),
        migrations.AddConstraint(
            model_name="invoice",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("number", ""), _negated=True), ("due_on__gte", models.F("issued_on"))
                ),
                name="invoice_typed_chk",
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
                condition=models.Q(
                    ("kind__in", ["own_text", "comparison", "table", "offer", "reminder"])
                ),
                name="outreachmail_kind_chk",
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
                            "plant_gone",
                            "sender_incomplete",
                            "not_connected",
                            "credential_refused",
                            "address_rejected",
                            "daily_limit",
                            "not_sent",
                            "day_over",
                            "restored",
                            "offer_expired",
                            "offer_answered",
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
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("kind__in", ("comparison", "table")), _negated=True),
                    ("comparison__isnull", False),
                    _connector="OR",
                ),
                name="outreachmail_comparison_chk",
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
            model_name="outreachfile",
            constraint=models.UniqueConstraint(
                fields=("mail", "name"), name="outreachfile_name_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    (
                        "state__in",
                        [
                            "draft",
                            "open",
                            "talking",
                            "accepted",
                            "declined",
                            "new_terms",
                            "undelivered",
                        ],
                    )
                ),
                name="offer_state_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.UniqueConstraint(
                fields=("year", "counter"), name="offer_number_uniq"
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("typed_firm_key", ""), ("plant__isnull", True), _connector="OR"
                ),
                name="offer_firm_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("net_price__gt", 0),
                    ("total_price__gte", models.F("net_price")),
                    ("vat_rate__gte", 0),
                ),
                name="offer_price_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("ends_on__gt", models.F("starts_on")),
                    ("valid_until__lte", models.F("ends_on")),
                ),
                name="offer_dates_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("extended_until__isnull", True),
                    models.Q(
                        ("extended_until__gt", models.F("valid_until")),
                        ("extended_until__lte", models.F("ends_on")),
                    ),
                    _connector="OR",
                ),
                name="offer_extended_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("issued_on__isnull", True), ("state", "draft")),
                    models.Q(
                        models.Q(("state", "draft"), _negated=True),
                        ("issued_on__isnull", False),
                        ("issued_on__lte", models.F("valid_until")),
                        models.Q(("seller_name", ""), _negated=True),
                        models.Q(("seller_mailbox", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="offer_issued_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(
                        ("accepted_on__isnull", False),
                        ("state", "accepted"),
                        ("accepted_on__gte", models.F("issued_on")),
                        ("accepted_on__lte", models.F("ends_on")),
                        models.Q(("accepted_by", ""), _negated=True),
                        models.Q(("accepted_role", ""), _negated=True),
                        models.Q(("acceptance", ""), _negated=True),
                    ),
                    models.Q(
                        models.Q(("state", "accepted"), _negated=True),
                        ("acceptance", ""),
                        ("accepted_on__isnull", True),
                    ),
                    _connector="OR",
                ),
                name="offer_accepted_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ("confirmed_on__isnull", True),
                    models.Q(("confirmed_on__gte", models.F("accepted_on")), ("state", "accepted")),
                    _connector="OR",
                ),
                name="offer_confirmed_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(("end_asked_by", ""), ("ended_on__isnull", True)),
                    models.Q(
                        ("state", "accepted"),
                        ("ended_on__gte", models.F("accepted_on")),
                        ("ended_on__lte", models.F("ends_on")),
                        models.Q(("end_asked_by", ""), _negated=True),
                    ),
                    _connector="OR",
                ),
                name="offer_ended_chk",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")),
                    models.Q(
                        ("ended_on__isnull", True),
                        ("ended_on__gte", models.F("starts_on")),
                        _connector="OR",
                    ),
                    ("plant__isnull", False),
                ),
                expressions=[
                    ("plant", "="),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "starts_on",
                            django.db.models.functions.comparison.Coalesce("ended_on", "ends_on"),
                        ),
                        "&&",
                    ),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=django.db.models.functions.comparison.Coalesce(
                                    "extended_until", "valid_until"
                                ),
                            ),
                        ),
                        "&&",
                    ),
                ],
                name="offer_plant_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")),
                    models.Q(
                        ("ended_on__isnull", True),
                        ("ended_on__gte", models.F("starts_on")),
                        _connector="OR",
                    ),
                    models.Q(("typed_firm_key", ""), _negated=True),
                ),
                expressions=[
                    ("typed_firm_key", "="),
                    ("plant_key", "="),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "starts_on",
                            django.db.models.functions.comparison.Coalesce("ended_on", "ends_on"),
                        ),
                        "&&",
                    ),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=django.db.models.functions.comparison.Coalesce(
                                    "extended_until", "valid_until"
                                ),
                            ),
                        ),
                        "&&",
                    ),
                ],
                name="offer_typed_plant_excl",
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
