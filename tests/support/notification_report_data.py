from datetime import date

import pytest
from django.utils import timezone

from pyracast.accounts.authorization import Member
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.capacity import Values
from pyracast.plants.models import Plant
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from tests.support.domain import NOW, System, plant_today
from tests.support.notifications import SLOT, configured


def report_delivery(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[System, Plant, NotificationDelivery]:
    monkeypatch.setattr(timezone, "now", lambda: NOW)
    system, _ = configured()
    plant = create_plant(
        Member(system.member),
        system.tenant.pk,
        system.region.pk,
        PlantParameters(production_start=date(2025, 10, 23), name="Electrical plant"),
        Values(100, 130, plant_today(), mounting_type="fixed"),
    )
    return system, plant, NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])
