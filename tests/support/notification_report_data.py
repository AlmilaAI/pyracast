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
from tests.support.domain import NOW, ProviderSystem, System, plant_today, with_provider_site
from tests.support.notification_preparation import complete_saved
from tests.support.notifications import SLOT, configured


def report_delivery(
    monkeypatch: pytest.MonkeyPatch, *, with_snapshot: bool = True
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
    if with_snapshot:
        provider = with_provider_site(system)
        return provider, plant, saved_delivery(provider)
    return system, plant, NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])


def saved_delivery(system: ProviderSystem) -> NotificationDelivery:
    snapshot = complete_saved(system)
    delivery = NotificationDelivery.objects.get(pk=enqueue_due(SLOT)[0])
    delivery.snapshot = snapshot
    return delivery
