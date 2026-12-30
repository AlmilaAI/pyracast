from typing import Any, ClassVar

from django.db import migrations, models

STATES = (
    ("draft", "Draft"),
    ("open", "Open"),
    ("talking", "Talking"),
    ("accepted", "Accepted"),
    ("declined", "Declined"),
    ("new_terms", "New Terms"),
    ("undelivered", "Undelivered"),
    ("closed", "Closed"),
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
)


class Migration(migrations.Migration):
    dependencies: ClassVar[list[Any]] = [("outreach", "0004_proof_request")]

    operations: ClassVar[list[migrations.operations.base.Operation]] = [
        migrations.RemoveConstraint(model_name="offer", name="offer_state_chk"),
        migrations.AlterField(
            model_name="offer",
            name="state",
            field=models.CharField(choices=STATES, default="draft", max_length=11),
        ),
        migrations.AddConstraint(
            model_name="offer",
            constraint=models.CheckConstraint(
                condition=models.Q(state__in=[value for value, _ in STATES]),
                name="offer_state_chk",
            ),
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
