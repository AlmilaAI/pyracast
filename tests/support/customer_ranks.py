from datetime import datetime

from django.contrib.auth.models import User

from pyracast.errors import CONTACT_EMAIL
from pyracast.notifications.models import ReminderRecipient, ReminderSchedule
from pyracast.plants.models import Plant
from tests.support.domain import NOW, System


def only_pyracast_looks(system: System) -> None:
    User.objects.filter(pk=system.member.pk).update(email=CONTACT_EMAIL)


def mail_to(
    plant: Plant, *, enabled: bool = True, effective_from: datetime = NOW
) -> ReminderRecipient:
    schedule = ReminderSchedule.objects.create(
        region=plant.region, enabled=enabled, effective_from=effective_from
    )
    return ReminderRecipient.objects.create(
        schedule=schedule, address="plant@example.com", key="plant@example.com"
    )
