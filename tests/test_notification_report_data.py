import json
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from io import BytesIO
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership
from pyracast.forecasts.models import CollectionJob, ForecastSnapshot, RequestAttempt
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.mail import build_unavailable_message
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import compose
from pyracast.plants.models import Plant, PlantMethodFacts
from pyracast.trash import trash_region
from tests.support.domain import System
from tests.support.incident_calibration import incident
from tests.support.method_email import TODAY, TOMORROW, issue, prepared_message
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.method_email import stable_workbook as stable_workbook
from tests.support.notification_groups import second_workspace
from tests.support.notifications import (
    SLOT,
    prepare_without_wait,
    queue_forecast_slot,
    save_forecast_schedule,
)
from tests.support.plant_operations import set_plant_inverter
from tests.support.trash_operations import sibling_plant

pytestmark = pytest.mark.django_db(transaction=True)


def _assert_mail_names(message: bytes, *, plant: str, subject: str, forecast: bool = True) -> None:
    payload = json.loads(message)
    state = "forecast" if forecast else "no forecast"
    assert payload["subject"] == f"{subject}: {state} for Wed 11 Nov · Tenant"
    assert payload["body"].splitlines()[:2] == [
        f"{plant}: generation forecast",
        "Workspace: Tenant",
    ]
    assert f">{plant}</h1>" in payload["html"]
    assert ">Workspace: Tenant</p>" in payload["html"]
    if "(#" not in plant:
        assert all("(#" not in payload[key] for key in ("subject", "body", "html"))


def test_an_equal_name_in_another_workspace_leaves_the_entire_message_unchanged(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    alone = prepared_message(delivery.pk)
    other = second_workspace(system, name=system.tenant.name)
    Membership.objects.create(tenant=other.tenant, user=system.member)
    Plant.objects.create(region=other.region, name=plant.name)
    together = prepared_message(delivery.pk)
    assert together == alone
    _assert_mail_names(alone, plant="Electrical plant", subject="Electrical plant")


def test_a_binned_plant_cannot_make_an_active_name_ambiguous(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    stable_workbook: None,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    other = sibling_plant(system)
    distinct = prepared_message(delivery.pk)
    Plant.objects.filter(pk=other.pk).update(name=plant.name)
    trash_region(Member(system.member), system.tenant.pk, other.region_id)
    after_deletion = prepared_message(delivery.pk)
    assert after_deletion == distinct
    _assert_mail_names(distinct, plant="Electrical plant", subject="Electrical plant")


@pytest.mark.parametrize(
    ("first", "second", "full_second", "shown_first", "shown_second"),
    [
        ("East Park", "EAST\u202e  PARK", "EAST PARK", "East Park", "EAST PARK"),
        (
            "A" * 27 + " North",
            "A" * 27 + " South",
            "A" * 27 + " South",
            "A" * 27 + "…",
            "A" * 27 + "…",
        ),
    ],
    ids=["cleaned", "truncated"],
)
def test_both_plants_with_the_same_subject_label_show_their_own_number(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    first: str,
    second: str,
    full_second: str,
    shown_first: str,
    shown_second: str,
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    other = sibling_plant(system)
    Plant.objects.filter(pk=plant.pk).update(name=first)
    Plant.objects.filter(pk=other.pk).update(name=second)
    schedule = save_forecast_schedule(replace(system, region=other.region), ["second@example.com"])
    other_delivery = queue_forecast_slot(schedule, 0)
    for item, full, short, forecast in (
        (delivery, first, shown_first, True),
        (other_delivery, full_second, shown_second, False),
    ):
        number = f" (#{item.schedule.region_id})"
        _assert_mail_names(
            prepared_message(item.pk),
            plant=full + number,
            subject=short + number,
            forecast=forecast,
        )
        plain, _ = build_unavailable_message(item)
        assert plain.subject == f"{short}{number}: no forecast for Wed 11 Nov · Tenant"
        assert plain.body.splitlines()[:2] == [full + number, "Workspace: Tenant"]


def test_report_uses_the_pinned_issue_and_outage_without_external_work(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    outage = incident(system, plant, SLOT - timedelta(hours=2), None)
    sources = (RequestAttempt, CollectionJob, ForecastSnapshot)
    counts = [model.objects.count() for model in sources]

    context = compose(delivery, SLOT).context
    tomorrow = cast(list[dict[str, Any]], context["days"])[1]

    assert context["plant_id"] == plant.pk
    assert "configuration_id" not in context
    assert tomorrow["issue_id"] == selected.pk
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage"]["energy_mwh"] == 0
    assert tomorrow["outage_status"] == "estimated"
    assert tomorrow["incident_revision_ids"] == [outage.revisions.get().pk]
    assert len(tomorrow["normal"]["intervals"]) == 24
    assert [model.objects.count() for model in sources] == counts


def test_report_holds_incidents_recorded_by_its_composition_moment(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    composed = SLOT + timedelta(minutes=2)
    monkeypatch.setattr(timezone, "now", lambda: SLOT + timedelta(minutes=1))
    known = incident(system, plant, SLOT - timedelta(minutes=15), None)
    monkeypatch.setattr(timezone, "now", lambda: composed + timedelta(minutes=1))
    incident(system, plant, SLOT - timedelta(hours=1), SLOT - timedelta(minutes=30))
    issue(facts, TODAY, SLOT - timedelta(hours=24), 80)
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)

    context = compose(delivery, composed).context
    today, tomorrow = cast(list[dict[str, Any]], context["days"])

    assert tomorrow["issue_id"] == selected.pk
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage"] is not None
    known_revision = [known.revisions.get().pk]
    assert tomorrow["incident_revision_ids"] == known_revision
    assert today["incident_revision_ids"] == known_revision


def test_a_calculation_defect_is_not_left_out_as_an_unavailable_day(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)

    def defect(*args: object, **kwargs: object) -> None:
        raise KeyError("energy_mwh")

    monkeypatch.setattr("pyracast.notifications.report_data.incident_scenario", defect)
    with pytest.raises(KeyError, match="energy_mwh"):
        compose(delivery, SLOT)


def test_unknown_reported_outage_keeps_normal_estimate_and_missing_scenario(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    incident(system, plant, SLOT - timedelta(hours=1), None, effect="unknown")
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    tomorrow = compose(delivery, SLOT).context["days"]
    tomorrow = cast(list[dict[str, Any]], tomorrow)[1]
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage_status"] == "unknown_impact"
    assert tomorrow["outage"]["daylight"]["energy_mwh"] is None
    assert all(row["energy_mwh"] is None for row in tomorrow["outage"]["intervals"])


def test_frozen_report_survives_later_input_changes_and_retry(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, plant, delivery, facts = method_email
    issue(facts, TOMORROW, SLOT - timedelta(hours=2), 50)
    prepare_without_wait(delivery, SLOT)
    assert delivery.prepared_message is not None
    original = delivery.prepared_message["report_context"]
    Plant.objects.filter(pk=plant.pk).update(name="Later name")
    assert plant.current_configuration_id is not None
    set_plant_inverter(plant, 260)
    issue(facts, TOMORROW, SLOT, 75)
    prepared = delivery.prepared_message
    prepare_without_wait(delivery, SLOT + timedelta(minutes=3))
    assert delivery.prepared_message == prepared
    assert cast(dict[str, Any], original)["plant_name"] == "Electrical plant"
    assert system.region.revision == delivery.region_revision


def empty(values: list[Any]) -> bool:
    return all(value is None for value in values)


def test_the_sent_workbook_lists_the_daylight_hours_of_both_days_under_the_totals(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
) -> None:
    system, _, delivery, facts = method_email
    issue(facts, TODAY, SLOT - timedelta(days=1), 55)
    issue(facts, TOMORROW, SLOT - timedelta(hours=1), 75)
    prepare_without_wait(delivery, SLOT)
    delivered = process_notification(delivery.pk, SLOT)
    assert delivered
    (message,) = mail.outbox
    book = load_workbook(BytesIO(cast(bytes, message.attachments[0][1])))
    (sheet,) = book.worksheets
    cells = [[cell.value for cell in row] for row in sheet.iter_rows()]
    heading = next(row for row, values in enumerate(cells) if values[0] == "Hourly values")
    zone = ZoneInfo(system.binding.timezone)
    today = SLOT.astimezone(zone).date()
    tomorrow = today + timedelta(days=1)
    totals = {row[0].date(): row[2] for row in cells[:heading] if isinstance(row[0], datetime)}
    hours: dict[date, list[tuple[datetime, datetime, float]]] = {today: [], tomorrow: []}
    header = ["From", "To", "Forecast (MWh)"]
    day = None
    for row_number, row in enumerate(cells[heading + 1 :], start=heading + 2):
        start, end, value, *_ = row
        number_format = sheet.cell(row_number, 1).number_format
        if empty(row) or row == header or '"Forecast data: "' in number_format:
            continue
        if isinstance(start, datetime) and start.time() == time() and empty(row[1:]):
            day = start.date()
            continue
        assert isinstance(start, datetime), row
        assert isinstance(end, datetime), row
        assert isinstance(value, int | float), row
        assert day is not None
        hours[day].append((start, end, value))
    assert hours[today]
    assert hours[tomorrow]
    assert sum(value for *_, value in hours[tomorrow]) == pytest.approx(totals[tomorrow], abs=0.005)
    for day, rows in hours.items():
        sunrise = datetime.combine(day, time(9))
        sunset = datetime.combine(day, time(11))
        assert rows == sorted(rows)
        for start, end, _ in rows:
            assert start < end
            assert start < sunset
            assert end > sunrise
