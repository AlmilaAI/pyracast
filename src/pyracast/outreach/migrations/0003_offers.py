from typing import ClassVar

import django.contrib.postgres.constraints
import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models
from django.db.migrations.operations.base import Operation

import pyracast.outreach.models


class Migration(migrations.Migration):
    dependencies: ClassVar[list[tuple[str, str]]] = [
        ("accounts", "0015_workspace_designation_and_service_cursors"),
        ("outreach", "0002_comparisons"),
        ("plants", "0046_open_blend_v5_shared"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations: ClassVar[list[Operation]] = [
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
            ],
        ),
        migrations.CreateModel(
            name="OfferCounter",
            fields=[
                ("year", models.PositiveSmallIntegerField(primary_key=True, serialize=False)),
                ("last", models.PositiveIntegerField()),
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
            ],
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_kind_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_held_back_chk",
        ),
        migrations.RemoveConstraint(
            model_name="outreachmail",
            name="outreachmail_comparison_chk",
        ),
        migrations.AddField(
            model_name="outreachmail",
            name="message_id",
            field=models.CharField(blank=True, default="", max_length=320),
        ),
        migrations.AlterField(
            model_name="outreachmail",
            name="held_back",
            field=models.CharField(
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
        migrations.AlterField(
            model_name="outreachmail",
            name="kind",
            field=models.CharField(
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
                    models.Q(("kind__in", ("comparison", "table")), _negated=True),
                    ("comparison__isnull", False),
                    _connector="OR",
                ),
                name="outreachmail_comparison_chk",
            ),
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
            name="plant",
            field=models.ForeignKey(
                null=True, on_delete=django.db.models.deletion.SET_NULL, to="plants.plant"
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
        migrations.AddField(
            model_name="outreachfile",
            name="mail",
            field=models.ForeignKey(
                on_delete=django.db.models.deletion.CASCADE,
                related_name="files",
                to="outreach.outreachmail",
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
                        ("accepted_on__lte", models.F("valid_until")),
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
            constraint=django.contrib.postgres.constraints.ExclusionConstraint(
                condition=models.Q(
                    ("state__in", ("open", "talking", "accepted")), ("plant__isnull", False)
                ),
                expressions=[
                    ("plant", "="),
                    (pyracast.outreach.models.DaysInclusive("starts_on", "ends_on"), "&&"),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=models.F("valid_until"),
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
                    models.Q(("typed_firm_key", ""), _negated=True),
                ),
                expressions=[
                    ("typed_firm_key", "="),
                    ("plant_key", "="),
                    (pyracast.outreach.models.DaysInclusive("starts_on", "ends_on"), "&&"),
                    (
                        pyracast.outreach.models.DaysInclusive(
                            "issued_on",
                            models.Case(
                                models.When(state="accepted", then=None),
                                default=models.F("valid_until"),
                            ),
                        ),
                        "&&",
                    ),
                ],
                name="offer_typed_plant_excl",
            ),
        ),
        migrations.AddConstraint(
            model_name="outreachfile",
            constraint=models.UniqueConstraint(
                fields=("mail", "name"), name="outreachfile_name_uniq"
            ),
        ),
    ]
