from datetime import date, datetime, time, timedelta
from io import BytesIO
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from django.core import mail
from django.utils import timezone
from openpyxl import load_workbook

from pyracast.forecasts.models import CollectionJob, ForecastSnapshot, RequestAttempt
from pyracast.notifications.jobs import process_notification
from pyracast.notifications.models import NotificationDelivery
from pyracast.notifications.preparation import compose
from pyracast.plants.models import Plant, PlantConfiguration, PlantMethodFacts
from tests.support.domain import System
from tests.support.incident_calibration import incident
from tests.support.method_email import TODAY, TOMORROW, issue
from tests.support.method_email import local_mail as local_mail
from tests.support.method_email import method_email as method_email
from tests.support.notifications import SLOT, prepare_without_wait

pytestmark = pytest.mark.django_db(transaction=True)


def test_report_uses_the_pinned_issue_and_outage_without_external_work(
    method_email: tuple[System, Plant, NotificationDelivery, PlantMethodFacts],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant, delivery, facts = method_email
    selected = issue(facts, TOMORROW, SLOT - timedelta(hours=1), 50)
    monkeypatch.setattr(timezone, "now", lambda: SLOT - timedelta(minutes=1))
    outage = incident(system, plant, SLOT - timedelta(hours=2), None, available_dc_mw=46)
    sources = (RequestAttempt, CollectionJob, ForecastSnapshot)
    counts = [model.objects.count() for model in sources]

    context = compose(delivery, SLOT).context
    tomorrow = cast(list[dict[str, Any]], context["days"])[1]

    assert context["plant_id"] == plant.pk
    assert "configuration_id" not in context
    assert tomorrow["issue_id"] == selected.pk
    assert tomorrow["normal"]["energy_mwh"] == 100
    assert tomorrow["outage"]["energy_mwh"] == 50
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
    incident(system, plant, SLOT - timedelta(hours=1), None, available_dc_mw=None)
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
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        inverter_capacity_mw=260
    )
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
    assert process_notification(delivery.pk, SLOT)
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
