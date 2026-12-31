from typing import Any, ClassVar

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models

EVENTS = (
    ("entered", "Entered"),
    ("still_open", "Still Open"),
    ("refused_there", "Refused There"),
    ("refusal_told", "Refusal Told"),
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
    ("not_in_register", "Not In Register"),
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("outreach", "0005_closed_by_deletion"),
    ]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.CreateModel(
            name="RegisterEvent",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True, primary_key=True, serialize=False, verbose_name="ID"
                    ),
                ),
                ("address", models.EmailField(max_length=254)),
                ("event", models.CharField(choices=EVENTS, max_length=13)),
                ("happened_at", models.DateTimeField()),
                ("note", models.CharField(blank=True, default="", max_length=300)),
                (
                    "recorded_by",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.PROTECT, to=settings.AUTH_USER_MODEL
                    ),
                ),
            ],
            options={
                "indexes": [
                    models.Index(fields=["address", "-id"], name="registerevent_newest_idx")
                ],
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(event__in=[value for value, _ in EVENTS]),
                        name="registerevent_event_chk",
                    )
                ],
            },
        ),
        # Nobody ever used it, and a look alone says nothing about an entry.
        migrations.RemoveField(model_name="contact", name="iys_checked_at"),
        migrations.AddField(
            model_name="contact", name="requested_on", field=models.DateField(null=True)
        ),
        migrations.AddConstraint(
            model_name="contact",
            constraint=models.CheckConstraint(
                condition=models.Q(requested_on__isnull=True) | ~models.Q(request=""),
                name="contact_requested_chk",
            ),
        ),
        migrations.AddField(
            model_name="outreachrecipient",
            name="grounds",
            field=models.CharField(blank=True, db_default="", default="", max_length=400),
        ),
        migrations.AddField(
            model_name="senderdetails",
            name="trade_name",
            field=models.CharField(blank=True, db_default="", default="", max_length=200),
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
    ]
