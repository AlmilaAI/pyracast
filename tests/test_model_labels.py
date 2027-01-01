from collections.abc import Iterator
from datetime import UTC, datetime

import pytest
from django.core.exceptions import FieldDoesNotExist
from django.db import models

from pyracast.accounts.models import Tenant
from pyracast.incidents.models import StopDecision
from pyracast.notifications.models import (
    DeliveryRecipient,
    MailReturn,
    NotificationDelivery,
    NotificationSettings,
    ReminderMemberRole,
    ReminderRecipient,
    ReminderRecipientTie,
    ReminderSchedule,
    UnreachableAddress,
)
from pyracast.orchestration.models import DispatcherStatus
from pyracast.plants.models import (
    MethodIssue,
    Plant,
    PlantConfiguration,
    PlantEvent,
    ProductionObservation,
)
from pyracast.platform_admin.site import site
from pyracast.regions.models import AuditEvent, Region, RegionLocationChangeRequest

START = datetime(2026, 11, 9, 10, tzinfo=UTC)


def displayed_models() -> Iterator[type[models.Model]]:
    for model, model_admin in site._registry.items():
        yield model
        for name in (*model_admin.list_display, *(model_admin.fields or ())):
            try:
                field = model._meta.get_field(str(name))
            except FieldDoesNotExist:
                continue
            if isinstance(field.related_model, type):
                yield field.related_model


def test_every_model_the_console_shows_has_its_own_label() -> None:
    unlabelled = {
        model._meta.label
        for model in displayed_models()
        if model.__module__.startswith("pyracast.") and model.__str__ is models.Model.__str__
    }
    assert unlabelled == set()


@pytest.mark.parametrize(
    ("row", "label"),
    [
        (Tenant(name="Acme Energy"), "Acme Energy"),
        (Region(name="Bursa field"), "Bursa field"),
        (Plant(name="Bursa plant"), "Bursa plant"),
        (PlantConfiguration(plant_id=4, revision=2), "Plant 4 revision 2"),
        (AuditEvent(action="region_approved", revision=3), "region_approved at revision 3"),
        (
            ProductionObservation(plant_id=4, starts_at=START),
            "Plant 4 from 2026-11-09T10:00:00+00:00",
        ),
        (
            MethodIssue(pk=11, plant_id=4, status="issued"),
            "Forecast issue 11 of plant 4: issued",
        ),
        (PlantEvent(action="plant_renamed", plant_id=4), "plant_renamed on plant 4"),
        (
            NotificationDelivery(pk=12, schedule_id=7, status="sent"),
            "Forecast email 12 of schedule 7: sent",
        ),
        (ReminderSchedule(region_id=3), "Forecast email of region 3"),
        (ReminderRecipient(pk=5, schedule_id=7), "Recipient 5 of schedule 7"),
        (
            ReminderRecipientTie(recipient_id=5, membership_id=2),
            "Recipient 5 tied to membership 2",
        ),
        (
            ReminderMemberRole(schedule_id=7, membership_id=2),
            "Role of membership 2 in schedule 7",
        ),
        (DeliveryRecipient(pk=6, delivery_id=12), "Recipient 6 of delivery 12"),
        (MailReturn(delivery_id=12), "Return of delivery 12"),
        (UnreachableAddress(pk=8), "Unreachable address 8"),
        (
            RegionLocationChangeRequest(pk=1, region_id=3, status="pending"),
            "Location change 1 of region 3: pending",
        ),
        (StopDecision(pk=3, plant_id=4, verdict="price"), "Stop 3 of plant 4: price"),
        (DispatcherStatus(phase="method"), "method"),
        (NotificationSettings(), "Forecast email settings"),
    ],
    ids=lambda value: type(value).__name__ if isinstance(value, models.Model) else None,
)
def test_console_labels_name_the_row(row: models.Model, label: str) -> None:
    assert str(row) == label
