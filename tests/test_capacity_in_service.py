from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.conf import LazySettings
from django.utils import timezone

from pyracast.forecast_method.contract import DatedFacts, MethodInput
from pyracast.irradiance import local_day_bounds
from pyracast.plants.models import MethodIssue, ProductionObservation
from pyracast.regions.zones import ISTANBUL_ZONE
from tests.support.method_issues import fake_version, recorded_access, weather_transport
from tests.support.plant_capacity import (
    MORNING,
    TODAY,
    CapacitySite,
    deliver,
    exported_inputs,
    make_capacity_site,
    period,
)

pytestmark = pytest.mark.django_db(transaction=True)

DAY = timedelta(days=1)
HOUR = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
DC = 130.48
EXPORT = 99.85
STATIONS = 28
FIRST_ROW = TODAY - 100 * DAY


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ISTANBUL_ZONE)[0]


def plant_site(monkeypatch: pytest.MonkeyPatch, label: str = "") -> CapacitySite:
    return make_capacity_site(
        monkeypatch, [period(FIRST_ROW, EXPORT, DC, stations=STATIONS)], label=label
    )


def meter_days(site: CapacitySite, first: date, last: date) -> set[datetime]:
    configuration = site.plant.current_configuration
    assert configuration is not None
    start, end = midnight(first), midnight(last + DAY)
    hours = [start + offset * HOUR for offset in range((end - start) // HOUR)]
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=site.plant,
            configuration=configuration,
            starts_at=hour,
            ends_at=hour + HOUR,
            energy_mwh=12.0,
            source="Plant meter",
            recorded_by=site.system.member,
        )
        for hour in hours
    )
    return set(hours)


def record_outage(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, at: datetime, **values: Any
) -> None:
    monkeypatch.setattr(timezone, "now", lambda: at)
    response = site.client.post(
        f"{site.plant_url}outages/",
        {"kind": "inverter", "title": "Stations out", **values},
        content_type="application/json",
    )
    assert response.status_code == 201, response.content


def morning_inputs(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings, slot: datetime
) -> tuple[list[MethodIssue], MethodInput]:
    """The issue rows and the one input every phase of the morning gave the method."""
    monkeypatch.setattr(timezone, "now", lambda: slot)
    recorded_access(monkeypatch, settings)
    calls = fake_version(monkeypatch)
    weather_transport(monkeypatch)
    issues = deliver(site, slot)
    assert {row.status for row in issues} == {"issued"}
    first, *others = calls
    assert all((call.plant, call.meter) == (first.plant, first.meter) for call in others), (
        "every phase reads the same facts and meter"
    )
    return issues, first


def test_a_recorded_partial_loss_keeps_its_meter_hours_and_scales_the_panels_from_its_first_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = plant_site(monkeypatch)
    first_day = TODAY - 10 * DAY
    metered = meter_days(site, first_day - 2 * DAY, TODAY - DAY)
    record_outage(
        site,
        monkeypatch,
        MORNING - MINUTE,
        starts_at=midnight(first_day).isoformat(),
        available_dc_mw=DC * 25 / STATIONS,
    )

    _, inputs = morning_inputs(site, monkeypatch, settings, MORNING)

    assert metered - {hour.start for hour in inputs.meter} == set()
    assert inputs.plant.facts_by_date == (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(first_day, DC * 25 / STATIONS, EXPORT),
    )
    exported_inputs(site, MORNING)


def test_a_late_entry_applies_from_the_faults_first_day_like_one_entered_that_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    first_day = TODAY - 40 * DAY
    outage = {
        "starts_at": midnight(first_day).isoformat(),
        "available_dc_mw": DC * 26 / STATIONS,
    }
    on_time = plant_site(monkeypatch, label="on time")
    meter_days(on_time, first_day - 2 * DAY, TODAY - DAY)
    record_outage(on_time, monkeypatch, midnight(first_day) + MINUTE, **outage)
    _, expected = morning_inputs(on_time, monkeypatch, settings, MORNING)

    late = plant_site(monkeypatch, label="late")
    meter_days(late, first_day - 2 * DAY, TODAY - DAY)
    earlier, _ = morning_inputs(late, monkeypatch, settings, MORNING - DAY)
    issued_before = [(row.pk, row.payloads, row.inputs) for row in earlier]
    record_outage(late, monkeypatch, MORNING - MINUTE, **outage)
    _, entered_late = morning_inputs(late, monkeypatch, settings, MORNING)

    assert entered_late.plant.facts_by_date == (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(first_day, DC * 26 / STATIONS, EXPORT),
    )
    assert entered_late.plant.facts_by_date == expected.plant.facts_by_date
    assert entered_late.meter == expected.meter
    refreshed = MethodIssue.objects.filter(pk__in=[pk for pk, _, _ in issued_before])
    assert [(row.pk, row.payloads, row.inputs) for row in refreshed.order_by("pk")] == sorted(
        issued_before, key=lambda row: row[0]
    )
    exported_inputs(late, MORNING - DAY)
    exported_inputs(late, MORNING)
