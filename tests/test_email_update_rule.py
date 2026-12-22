from datetime import date, datetime, time, timedelta
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.validation import validate_binding
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose
from pyracast.notifications.reminder_slot import update_slot
from pyracast.notifications.report_data import ReportDay
from pyracast.notifications.scheduler import enqueue_due
from pyracast.regions.models import Region
from pyracast.regions.operations import configure_binding, correct_location
from tests.support.approvals import approve_region
from tests.support.domain import FakeAdapter
from tests.support.method_email import issue
from tests.support.method_issues import enroll, neutral_plant
from tests.support.notifications import prepare_without_wait

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 12, 3)
ZONE = ZoneInfo("Europe/Istanbul")
YESTERDAY = DAY - timedelta(days=1)
TOMORROW = DAY + timedelta(days=1)


def at(clock: str, day: date = DAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ZONE)


@pytest.mark.parametrize(
    ("clock", "day"),
    [("00:00", YESTERDAY), ("08:39", YESTERDAY), ("08:40", DAY), ("09:30", DAY), ("23:59", DAY)],
)
def test_the_email_reference_uses_yesterday_only_before_the_morning_update(
    monkeypatch: pytest.MonkeyPatch, clock: str, day: date
) -> None:
    system, _ = neutral_plant(monkeypatch)
    binding = SiteBinding.objects.select_related("region").get(pk=system.binding.pk)
    schedule = ReminderSchedule(region=binding.region)
    delivery = NotificationDelivery(
        region_revision=binding.region_revision, schedule=schedule, scheduled_for=at(clock)
    )
    expected = at("08:40", day)
    assert update_slot(delivery, delivery.scheduled_for) == expected


@pytest.mark.parametrize("condition", ["approved", "pending", "without_facts", "other_zone"])
@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_reminder_settings_name_the_send_time_for_workspace_roles(
    monkeypatch: pytest.MonkeyPatch, condition: str, role: WorkspaceRole
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if condition != "without_facts":
        enroll(system, plant, monkeypatch, at=at("15:00", YESTERDAY))
    if condition == "pending":
        Region.objects.filter(pk=system.region.pk).update(status="pending", approved_binding=None)
    elif condition == "other_zone":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")

    monkeypatch.setattr(timezone, "now", lambda: at("08:00"))
    Membership.objects.filter(tenant=system.tenant, user=system.member).update(role=role)
    client = Client()
    client.force_login(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200, response.json()
    assert response.json()["send_time"] == "09:30"


@pytest.mark.parametrize("saved", [False, True])
def test_forecast_mail_that_was_never_turned_on_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, saved: bool
) -> None:
    system, _ = neutral_plant(monkeypatch)
    if saved:
        ReminderSchedule.objects.create(region=system.region, effective_from=at("00:00"))
    client = Client()
    client.force_login(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200, response.json()
    assert response.json()["enabled"] is False
    assert enqueue_due(at("09:30")) == []
    assert ReminderSchedule.objects.filter(region=system.region).exists() == saved


def test_email_just_before_the_update_carries_both_days_from_yesterdays_forecast(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    slot = at("08:40", YESTERDAY)
    shown = [issue(facts, day, slot, 31) for day in (DAY, TOMORROW)]
    sent = at("08:39")
    binding = SiteBinding.objects.select_related("region").get(pk=system.binding.pk)
    schedule = ReminderSchedule(region=binding.region, effective_from=slot)
    delivery = NotificationDelivery(
        region_revision=binding.region_revision,
        schedule=schedule,
        scheduled_for=sent,
        preparation_deadline=sent,
    )

    forecast = compose(delivery, sent, plant=plant)
    assert forecast.kind == "current"
    assert forecast.issue == shown[1]
    days = cast(list[ReportDay], forecast.context["days"])
    assert [(row["date"], row["issue_id"]) for row in days] == [
        (DAY.isoformat(), shown[0].pk),
        (TOMORROW.isoformat(), shown[1].pk),
    ]


def test_email_after_an_approved_move_uses_only_the_new_locations_forecasts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = neutral_plant(monkeypatch)
    facts = enroll(system, plant, monkeypatch)
    previous = at("08:40", YESTERDAY)
    for day in (DAY, TOMORROW):
        issue(facts, day, previous, 31)
    moved = at("15:00", YESTERDAY)
    monkeypatch.setattr(timezone, "now", lambda: moved)
    correct_location(
        Platform(system.admin),
        system.region.pk,
        expected_revision=system.region.revision,
        latitude=38,
        longitude=34,
    )
    binding = configure_binding(
        system.admin,
        system.region.pk,
        provider_account_id=system.account.pk,
        site_id="moved",
        capacity_kw=1,
        capacity_semantics_verified=True,
    )
    validate_binding(system.admin, binding.pk, FakeAdapter(), moved)
    approve_region(system.admin, system.region.pk, binding.pk, moved, verified_market_code=False)
    binding.refresh_from_db()
    plant.refresh_from_db()
    facts.refresh_from_db()
    schedule = ReminderSchedule.objects.create(region=plant.region, effective_from=moved)
    early = NotificationDelivery.objects.create(
        region_revision=binding.region_revision,
        schedule=schedule,
        scheduled_for=at("08:00"),
        available_at=at("08:00"),
        preparation_deadline=at("08:15"),
        language="en",
    )
    later = NotificationDelivery(
        region_revision=binding.region_revision,
        schedule=schedule,
        scheduled_for=at("09:00"),
        preparation_deadline=at("09:15"),
    )
    current = issue(facts, TOMORROW, at("08:40"), 18)

    early_forecast = compose(early, at("08:00"), plant=plant)
    assert early_forecast.kind == "unavailable"
    days = cast(list[ReportDay], early_forecast.context["days"])
    assert all(row["normal"] is None for row in days)
    prepare_without_wait(early, at("08:00"))
    assert early.prepared_message is not None
    assert "attachment_base64" not in early.prepared_message
    assert "62.0" not in early.prepared_message["body"]
    assert "62.0" not in early.prepared_message["html"]
    assert compose(later, at("09:00"), plant=plant).issue == current
    assert compose(later, at("09:00"), plant=plant).kind == "current"
