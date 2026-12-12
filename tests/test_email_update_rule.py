import json
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

import pytest
from django.test import Client
from django.utils import timezone

from pyracast.accounts.authorization import Platform
from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.forecasts.models import CollectionJob
from pyracast.forecasts.validation import validate_binding
from pyracast.notifications.models import NotificationDelivery, ReminderSchedule
from pyracast.notifications.preparation import compose
from pyracast.notifications.reminder_slot import update_slot
from pyracast.notifications.report_data import ReportDay
from pyracast.notifications.scheduler import enqueue_due
from pyracast.plants.approval import approve_region
from pyracast.regions.models import Region
from pyracast.regions.operations import configure_binding, correct_location
from tests.support.domain import FakeAdapter
from tests.support.method_email import issue
from tests.support.method_issues import enroll, neutral_plant
from tests.support.notifications import member_bound, prepare_without_wait

pytestmark = pytest.mark.django_db(transaction=True)
DAY = date(2026, 12, 3)
ZONE = ZoneInfo("Europe/Istanbul")
YESTERDAY = DAY - timedelta(days=1)
TOMORROW = DAY + timedelta(days=1)


class ClockCase(TypedDict):
    send: str
    previous: bool


def clock_cases() -> list[ClockCase]:
    path = Path(__file__).resolve().parents[1] / "web/tests/support/email-update-cases.json"
    cases: list[ClockCase] = json.loads(path.read_text(encoding="utf-8"))
    return cases


def at(clock: str, day: date = DAY) -> datetime:
    return datetime.combine(day, time.fromisoformat(clock), ZONE)


@pytest.mark.parametrize("case", clock_cases(), ids=lambda case: case["send"])
def test_the_email_reference_uses_yesterday_only_before_the_morning_update(
    monkeypatch: pytest.MonkeyPatch, case: ClockCase
) -> None:
    system, _ = neutral_plant(monkeypatch)
    binding = SiteBinding.objects.select_related("region").get(pk=system.binding.pk)
    schedule = ReminderSchedule(region=binding.region)
    delivery = NotificationDelivery(
        region_revision=binding.region_revision, schedule=schedule, scheduled_for=at(case["send"])
    )
    expected = at("08:40", YESTERDAY if case["previous"] else DAY)
    assert update_slot(delivery, delivery.scheduled_for) == expected


@pytest.mark.parametrize(
    ("condition", "expected"),
    [
        ("approved", "08:40"),
        ("first_morning", "08:40"),
        ("pending", None),
        ("revised", None),
        ("without_facts", None),
        ("other_zone", None),
    ],
)
@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_reminder_settings_include_the_morning_clock_for_workspace_roles(
    monkeypatch: pytest.MonkeyPatch, condition: str, expected: str | None, role: WorkspaceRole
) -> None:
    system, plant = neutral_plant(monkeypatch)
    if condition != "without_facts":
        enroll(system, plant, monkeypatch, at=at("15:00", YESTERDAY))
    if condition == "first_morning":
        CollectionJob.objects.filter(binding=system.binding, endpoint="forecasts").update(
            scheduled_for=datetime.combine(YESTERDAY, time(12), UTC)
        )
    elif condition == "pending":
        Region.objects.filter(pk=system.region.pk).update(status="pending", approved_binding=None)
    elif condition == "revised":
        Region.objects.filter(pk=system.region.pk).update(
            revision=system.binding.region_revision + 1
        )
    elif condition == "other_zone":
        Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")

    monkeypatch.setattr(timezone, "now", lambda: at("08:00"))
    Membership.objects.filter(tenant=system.tenant, user=system.member).update(role=role)
    client = Client()
    client.force_login(system.member)
    response = client.get(f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/")
    assert response.status_code == 200, response.json()
    assert response.json()["morning_update"] == expected


def test_reminder_preview_includes_the_morning_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = neutral_plant(monkeypatch)
    enroll(system, plant, monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: at("08:00"))
    client = Client()
    client.force_login(system.member)
    url = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/reminders/"
    response = client.post(
        f"{url}preview/",
        member_bound(
            client,
            url,
            {
                "enabled": True,
                "include_workspace_members": False,
                "language": "en",
                "recipients": ["forecast@example.com"],
                "times": ["09:00", "10:00"],
                "expected_revision": 0,
            },
        ),
        content_type="application/json",
    )
    assert response.status_code == 200, response.json()
    assert response.json()["morning_update"] == "08:40"


@pytest.mark.parametrize("saved", [False, True])
def test_only_an_unsaved_reminder_offers_the_starting_send_time(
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
    assert enqueue_due(at("09:00")) == []
    assert ReminderSchedule.objects.filter(region=system.region).exists() == saved
    assert response.json()["times"] == ([] if saved else ["09:00"])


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
