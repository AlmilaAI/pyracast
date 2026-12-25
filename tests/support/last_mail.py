from datetime import date

from django.contrib.auth.models import User
from django.utils import timezone

from pyracast.outreach.models import NOTICE, LastMailDay
from pyracast.plants.models import Plant


def named_day(plant: Plant, operator: User, day: date, *, told: bool = True) -> LastMailDay:
    """A trial whose last mail day stands, as if it was named and, if `told`, told in time."""
    return LastMailDay.objects.create(
        plant=plant,
        day=day,
        trial=True,
        set_by=operator,
        set_at=timezone.now() - 4 * NOTICE,
        told_on=day - NOTICE if told else None,
        told_by=operator if told else None,
    )
