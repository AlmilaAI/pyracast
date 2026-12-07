from datetime import datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.notifications.models import NotificationDelivery
from pyracast.plants.models import Plant, PlantMethodFacts
from tests.support.domain import System
from tests.support.method_email import SENDS, TOMORROW, UPDATE_LEAD, issue, morning_sends
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notification_preparation import complete_saved
from tests.support.notifications import SLOT

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture(params=["admin", "viewer"])
def reader(
    request: pytest.FixtureRequest,
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> Client:
    system, _, _, _ = method_email
    actor = system.member
    if request.param == "viewer":
        actor = User.objects.create(username="viewer")
        Membership.objects.create(tenant=system.tenant, user=actor, role=WorkspaceRole.VIEWER)
    client = Client()
    client.force_login(actor)
    return client


def history(client: Client, system: System, delivery: NotificationDelivery) -> dict[str, Any]:
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200
    entry: dict[str, Any] = next(
        row for row in response.json()["deliveries"] if row["id"] == delivery.pk
    )
    return entry


def test_history_keeps_delivery_outcome_without_snapshot_times(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts], reader: Client
) -> None:
    system, _, delivery, _ = method_email
    assert delivery.snapshot is not None
    delivery.status = "sent"
    delivery.sent_at = delivery.prepared_at = SLOT
    delivery.forecast_kind = "saved_partial"
    delivery.forecast_complete = False
    delivery.save()

    before = history(reader, system, delivery)
    delivery.snapshot = complete_saved(system, SLOT - timedelta(days=7))
    delivery.save(update_fields=("snapshot",))
    after = history(reader, system, delivery)

    assert (before["status"], before["forecast_status"], before["forecast_complete"]) == (
        "sent",
        "saved_partial",
        False,
    )
    assert datetime.fromisoformat(before["sent_at"]) == SLOT
    assert (before["collected_at"], before["source_age_seconds"], before["stale"]) == (
        None,
        None,
        None,
    )
    assert after == before


@pytest.mark.parametrize("kind", ["saved_complete", "current", "unavailable"])
def test_history_uses_the_update_time_and_the_stored_forecast_outcome(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    reader: Client,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    system, _, initial, facts = method_email
    _, delivery = morning_sends(system, initial)
    slot = SENDS[1] - UPDATE_LEAD
    selected = issue(facts, TOMORROW, slot, 75, delay=timedelta(minutes=2))
    delivery.snapshot = None
    delivery.method_issue = selected if kind != "unavailable" else None
    delivery.status = "sent"
    delivery.sent_at = delivery.prepared_at = SLOT
    delivery.forecast_kind = kind
    delivery.save()

    monkeypatch.setattr(timezone, "now", lambda: SLOT)
    before = history(reader, system, delivery)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(days=7))
    after = history(reader, system, delivery)

    assert before["forecast_status"] == kind
    if kind == "unavailable":
        assert (before["collected_at"], before["source_age_seconds"]) == (None, None)
    else:
        assert datetime.fromisoformat(before["collected_at"]) == slot
        assert before["source_age_seconds"] == (SLOT - slot).total_seconds()
    assert before["stale"] is (kind == "saved_complete")
    assert after == before
