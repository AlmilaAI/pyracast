"""What the operator sends to the firm by hand about the last mail day, in the language of the
plant's emails."""

from datetime import date, datetime, timedelta

from django.utils import translation
from django.utils.translation import gettext as _

from pyracast.notifications.formats import nearby_day
from pyracast.notifications.models import ReminderSchedule
from pyracast.outreach.models import SenderDetails
from pyracast.outreach.offers import open_offers
from pyracast.plants.capacity import local_day
from pyracast.regions.models import Region


def _language(region: Region) -> str:
    return ReminderSchedule.objects.get(region=region).language


def trial_letter(region: Region, plant_name: str, day: date) -> str:
    with translation.override(_language(region)):
        return "\n\n".join(
            (
                _(
                    "The free trial for %(plant)s has started. The last forecast email comes on "
                    "%(day)s; nothing is owed at the end."
                )
                % {"plant": plant_name, "day": nearby_day(day)},
                _(
                    "Please look at this: does the email come on time, does the file fit your "
                    "work, do the outages you enter show in the forecast. This period "
                    "alone does not show how close we are to your plan; for that I am sending "
                    "the last 12 months of your plant by the hour."
                ),
                _(
                    "Who will decide, and which documents does your purchasing department need "
                    "from us? If you tell me now, I will prepare them."
                ),
            )
        )


def end_letter(region: Region, plant_name: str, day: date, now: datetime) -> str:
    offers = open_offers(region, local_day(now, region.timezone))
    with translation.override(_language(region)):
        end = _(
            "The last forecast email for %(plant)s comes on %(day)s and covers %(next_day)s. From "
            "then on you need a forecast of your own. Your sign-in, past days and files stay "
            "open; no data is deleted."
        ) % {
            "plant": plant_name,
            "day": nearby_day(day),
            "next_day": nearby_day(day + timedelta(days=1)),
        }
        if not offers:
            return f"{end}\n\n{_('If you want to go on, write and we will send our offer.')}"
        offer = max(offers, key=lambda each: each.last_day)
        go_on = _(
            "To go on, it is enough to accept offer %(number)s by the end of %(day)s. If the "
            "decision is still open, write and we will extend it."
        ) % {"number": offer.number, "day": nearby_day(offer.last_day)}
        if sender := SenderDetails.objects.first():
            go_on = f"{go_on} {_('My telephone: %(phone)s') % {'phone': sender.phone}}"
        return f"{end}\n\n{go_on}"
