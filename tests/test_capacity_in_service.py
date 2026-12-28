from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import date, datetime, timedelta
from threading import Barrier
from typing import Any, cast

import httpx
import pytest
from django.conf import LazySettings
from django.db import close_old_connections, connection
from django.test import Client
from django.utils import timezone

from pyracast.forecast_method.contract import DatedFacts, MeterHour, MethodInput, MethodOutput
from pyracast.incidents.capacity_in_service import (
    dated_facts_in_service,
)
from pyracast.incidents.capacity_timeline import PartialOutage, capacity_timeline
from pyracast.incidents.evidence import select_incidents
from pyracast.incidents.models import PlantIncident
from pyracast.incidents.operations import live_partial_outages
from pyracast.local_time import local_day_bounds
from pyracast.method_forecasts import issue
from pyracast.method_forecasts.calculation import Calculation
from pyracast.method_forecasts.inputs import Prepared
from pyracast.plants.capacity import Row, capacity_rows, current_capacity
from pyracast.plants.models import MeasurementBasis, MethodIssue, ProductionObservation
from pyracast.regions.zones import ISTANBUL_ZONE
from pyracast.shared_correction.part_out import PartInService, WholePlantDay
from pyracast.shared_correction.version import BasedDay
from tests.support.forecast_replay import fixed_history
from tests.support.hosted_weather import horizontal_light, recorded_history
from tests.support.method_issues import (
    accept_any_record,
    fake_version,
    for_days,
    recorded_access,
    weather_transport,
)
from tests.support.open_blend import base_output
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
ZONE = ISTANBUL_ZONE


def midnight(day: date) -> datetime:
    return local_day_bounds(day, ZONE)[0]


def plant_site(
    monkeypatch: pytest.MonkeyPatch, label: str = "", rows: list[dict[str, Any]] | None = None
) -> CapacitySite:
    return make_capacity_site(
        monkeypatch, rows or [period(FIRST_ROW, EXPORT, DC, stations=STATIONS)], label=label
    )


def meter_days(
    site: CapacitySite, first: date, last: date, energy_mwh: float = 12.0
) -> set[datetime]:
    configuration = site.plant.current_configuration
    assert configuration is not None
    start, end = midnight(first), midnight(last + DAY)
    hours = [start + offset * HOUR for offset in range((end - start) // HOUR)]
    ProductionObservation.objects.bulk_create(
        ProductionObservation(
            plant=site.plant,
            configuration=configuration,
            measurement_basis=configuration.measurement_basis,
            starts_at=hour,
            ends_at=hour + HOUR,
            energy_mwh=energy_mwh,
            source="Plant meter",
            recorded_by=site.system.member,
        )
        for hour in hours
    )
    return set(hours)


def stations_out(first: date, numbers: list[int], back: date | None = None) -> dict[str, Any]:
    return {
        "effect": "stations_out",
        "stations_out": numbers,
        "starts_at": midnight(first).isoformat(),
        "ends_at": None if back is None else midnight(back).isoformat(),
    }


def panels_in_service(first: date, mw: float, back: date | None = None) -> dict[str, Any]:
    return {
        "effect": "reduced_capacity",
        "available_dc_mw": mw,
        "starts_at": midnight(first).isoformat(),
        "ends_at": None if back is None else midnight(back).isoformat(),
    }


def post_outage(client: Client, site: CapacitySite, **values: Any) -> Any:
    return client.post(
        f"{site.plant_url}outages/",
        {"kind": "inverter", "title": "Stations out", **values},
        content_type="application/json",
    )


def record_outage(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, at: datetime, **values: Any
) -> dict[str, Any]:
    monkeypatch.setattr(timezone, "now", lambda: at)
    response = post_outage(site.client, site, **values)
    assert response.status_code == 201, response.content
    created: dict[str, Any] = response.json()
    return created


def refusal(response: Any) -> tuple[int, str | None]:
    fields = response.json().get("fields", {})
    return response.status_code, ",".join(fields) or None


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
    assert_one_plant_and_meter(calls)
    return issues, calls[0]


def assert_one_plant_and_meter(calls: list[MethodInput]) -> None:
    first, *others = calls
    assert all((call.plant, call.meter) == (first.plant, first.meter) for call in others), (
        "every phase reads the same facts and meter"
    )


IRRADIANCE = (
    "shortwave_radiation",
    "direct_normal_irradiance",
    "diffuse_radiation",
    "direct_radiation",
)
TRAINING_DAYS = 70
METERED_MWH = 70.0


def bright_runs(request: httpx.Request) -> httpx.Response:
    """The recorded runs under a clear sky, so the export limit caps some target hours."""
    response = recorded_history(request)
    if "run" not in request.url.params:
        return response
    answer = response.json()
    hourly = answer["hourly"]
    for index, (stamp, ghi) in enumerate(
        zip(hourly["time"], hourly["shortwave_radiation"], strict=True)
    ):
        if not ghi:
            continue
        start = datetime.fromisoformat(stamp) - timedelta(hours=1)
        available = horizontal_light(start.date(), answer["latitude"], answer["longitude"])
        # The bright winter fixture represents a sun-facing slope.
        scale = min(2.5, 1.12 * float(available[start.hour]) / ghi)
        for field in IRRADIANCE:
            if hourly[field][index] is not None:
                hourly[field][index] *= scale
    return httpx.Response(200, json=answer)


@pytest.fixture
def weather_history() -> None:
    fixed_history(TODAY - (TRAINING_DAYS + 2) * DAY, TRAINING_DAYS + 2)


def trained(site: CapacitySite, monkeypatch: pytest.MonkeyPatch) -> set[datetime]:
    """A meter history long enough for the released method to fit its levels."""
    monkeypatch.setattr(timezone, "now", lambda: MORNING - 3 * DAY)
    return meter_days(site, TODAY - TRAINING_DAYS * DAY, TODAY - DAY, energy_mwh=METERED_MWH)


def released_morning(
    site: CapacitySite, monkeypatch: pytest.MonkeyPatch, settings: LazySettings, slot: datetime
) -> tuple[list[MethodIssue], list[MethodInput]]:
    """The issue rows of the released method and every input it was given."""
    monkeypatch.setattr(timezone, "now", lambda: slot)
    recorded_access(monkeypatch, settings)
    weather_transport(monkeypatch, bright_runs)
    calls: list[MethodInput] = []

    forecast = issue.forecast

    def released(
        calculation: Calculation, prepared: Prepared, asked: tuple[date, ...]
    ) -> MethodOutput:
        inputs = for_days(prepared, asked)
        calls.append(inputs)
        return forecast(calculation, prepared, asked)

    accept_any_record(monkeypatch)
    monkeypatch.setattr(issue, "forecast", released)
    issues = deliver(site, slot)
    assert {row.status for row in issues} == {"issued"}
    assert_one_plant_and_meter(calls)
    return issues, calls


def issued_power(row: MethodIssue) -> list[float | None]:
    assert row.steps is not None
    return [step["power_mw"] for step in row.steps]


def issued_hours(issues: list[MethodIssue]) -> dict[date, list[float | None]]:
    return {row.target_date: issued_power(row) for row in issues}


@pytest.mark.usefixtures("weather_history")
def test_stations_out_scale_the_panels_of_the_past_and_the_result_of_the_forecast(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = plant_site(monkeypatch)
    metered = trained(site, monkeypatch)
    record_outage(site, monkeypatch, MORNING - 2 * MINUTE, **stations_out(TODAY - 20 * DAY, [3, 7]))
    later = record_outage(
        site, monkeypatch, MORNING - MINUTE, **stations_out(TODAY - 10 * DAY, [15])
    )

    issues, calls = released_morning(site, monkeypatch, settings, MORNING)

    facts = (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(TODAY - 20 * DAY, DC * 26 / STATIONS, EXPORT),
        DatedFacts(TODAY - 10 * DAY, DC * 25 / STATIONS, EXPORT),
    )
    for inputs in calls:
        assert inputs.plant.facts_by_date == facts
        assert inputs.meter == tuple(MeterHour(hour, METERED_MWH) for hour in sorted(metered)), (
            "a partial outage keeps every meter hour as read"
        )
    scaled_history = (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(TODAY - 20 * DAY, DC * 26 / STATIONS, EXPORT * 26 / STATIONS),
        DatedFacts(TODAY - 10 * DAY, DC * 25 / STATIONS, EXPORT * 25 / STATIONS),
    )
    whole_from_the_first_day = [
        replace(
            inputs,
            plant=replace(
                inputs.plant,
                facts_by_date=(*scaled_history, DatedFacts(min(inputs.target_days), DC, EXPORT)),
            ),
        )
        for inputs in calls
    ]
    expected = {
        day.day: list(
            WholePlantDay.of(day, cast(BasedDay, day).uncapped_mw, EXPORT).left_by(
                [PartInService(25 / STATIONS, EXPORT * 25 / STATIONS)] * len(day.hours)
            )
        )
        for inputs in whole_from_the_first_day
        for day in base_output(inputs).days
    }
    issued = issued_hours(issues)
    assert issued.keys() == expected.keys()
    for day, hours in expected.items():
        assert issued[day] == pytest.approx(hours, rel=1e-12), "the day counts the whole plant"
    powers = [power for hours in expected.values() for power in hours if power is not None]
    assert max(powers) == pytest.approx(EXPORT * 25 / STATIONS)
    assert {len(row.inputs["incident_revision_ids"]) for row in issues} == {2}
    replayed = exported_inputs(site, MORNING)

    monkeypatch.setattr(timezone, "now", lambda: MORNING + HOUR)
    edited = site.client.put(
        f"{site.plant_url}outages/{later['id']}/",
        {
            "kind": "inverter",
            "title": "Stations out",
            "expected_revision": 1,
            **stations_out(TODAY - 10 * DAY, [15, 16]),
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    assert exported_inputs(site, MORNING) == replayed


def test_a_station_back_in_service_ends_its_share_on_that_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    site = plant_site(monkeypatch)
    meter_days(site, TODAY - 22 * DAY, TODAY - DAY)
    record_outage(site, monkeypatch, MORNING - 2 * MINUTE, **stations_out(TODAY - 20 * DAY, [3, 7]))
    record_outage(
        site,
        monkeypatch,
        MORNING - MINUTE,
        **stations_out(TODAY - 10 * DAY, [15], back=TODAY - 3 * DAY),
    )

    _, inputs = morning_inputs(site, monkeypatch, settings, MORNING)

    assert inputs.plant.facts_by_date == (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(TODAY - 20 * DAY, DC * 26 / STATIONS, EXPORT),
        DatedFacts(TODAY - 10 * DAY, DC * 25 / STATIONS, EXPORT),
        DatedFacts(TODAY - 3 * DAY, DC * 26 / STATIONS, EXPORT),
    )


def comparison(site: CapacitySite, day: date) -> Any:
    answer = site.client.get(
        f"{site.plant_url}performance/",
        {"start_date": day.isoformat(), "end_date": day.isoformat()},
    )
    assert answer.status_code == 200, answer.content
    return answer.json()["days"]


def frozen(site: CapacitySite, issues: list[MethodIssue]) -> list[tuple[Any, ...]]:
    fields = ("pk", "payloads", "outage_scenarios", "steps", "inputs")
    return list(
        MethodIssue.objects.filter(pk__in=[row.pk for row in issues])
        .order_by("pk")
        .values_list(*fields)
    )


@pytest.mark.usefixtures("weather_history")
def test_a_late_entry_applies_from_the_faults_first_day_like_one_entered_that_day(
    monkeypatch: pytest.MonkeyPatch, settings: LazySettings
) -> None:
    first_day = TODAY - 40 * DAY
    day_ahead = MORNING - 2 * DAY
    scored_day = TODAY - DAY
    outage = stations_out(first_day, [5, 9])
    on_time = plant_site(monkeypatch, label="on time")
    trained(on_time, monkeypatch)
    record_outage(on_time, monkeypatch, midnight(first_day) + MINUTE, **outage)
    released_morning(on_time, monkeypatch, settings, day_ahead)
    on_time_issues, (expected, *_) = released_morning(on_time, monkeypatch, settings, MORNING)

    late = plant_site(monkeypatch, label="late")
    trained(late, monkeypatch)
    earlier, _ = released_morning(late, monkeypatch, settings, day_ahead)
    monkeypatch.setattr(timezone, "now", lambda: MORNING - 2 * MINUTE)
    scored = comparison(late, scored_day)
    assert [day["reason"] for day in scored] == [None]
    assert all(day["compared_intervals"] > 0 for day in scored)
    issued_before = frozen(late, earlier)
    record_outage(late, monkeypatch, MORNING - MINUTE, **outage)
    late_issues, (entered_late, *_) = released_morning(late, monkeypatch, settings, MORNING)

    assert entered_late.plant.facts_by_date == (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(first_day, DC * 26 / STATIONS, EXPORT),
    )
    assert entered_late == expected
    assert issued_hours(late_issues) == issued_hours(on_time_issues)
    assert frozen(late, earlier) == issued_before
    [pending] = comparison(late, scored_day)
    assert pending["reason"] == "forecast_updating"
    assert pending["compared_intervals"] == 0
    assert pending["forecast_error_total_mwh"] is None
    assert pending["forecast_slot_at"] == scored[0]["forecast_slot_at"]
    exported_inputs(late, day_ahead)
    exported_inputs(late, MORNING)


def outage(
    first: date,
    back: date | None = None,
    stations: frozenset[int] | set[int] = frozenset(),
    panels: float | None = None,
) -> PartialOutage:
    return PartialOutage(
        midnight(first), None if back is None else midnight(back), frozenset(stations), panels
    )


ROW = Row(1, FIRST_ROW, EXPORT, DC, STATIONS)
DAY_ONE = TODAY - 30 * DAY


@pytest.mark.parametrize(
    ("outages", "expected"),
    [
        pytest.param(
            [outage(DAY_ONE, stations={10, 12}), outage(DAY_ONE, stations={12})],
            DC * 26 / 28,
            id="one-station-named-twice",
        ),
        pytest.param(
            [outage(DAY_ONE, stations={10, 12}), outage(DAY_ONE, stations={4})],
            DC * 25 / 28,
            id="distinct-stations-add",
        ),
        pytest.param(
            [outage(DAY_ONE, stations={10, 12}), outage(DAY_ONE, panels=120)],
            120,
            id="panel-total-below-the-stations",
        ),
        pytest.param(
            [outage(DAY_ONE, stations={10, 12}), outage(DAY_ONE, panels=125)],
            DC * 26 / 28,
            id="panel-total-above-the-stations",
        ),
        pytest.param(
            [outage(DAY_ONE, panels=120), outage(DAY_ONE, panels=125)],
            120,
            id="lowest-panel-total",
        ),
    ],
)
def test_records_of_one_day_combine_by_one_rule(
    outages: list[PartialOutage], expected: float
) -> None:
    assert capacity_timeline((ROW,), outages, ZONE).on(DAY_ONE).dc_mw == expected


@pytest.mark.parametrize(
    ("row", "stations"),
    [
        pytest.param(Row(1, FIRST_ROW, EXPORT, DC), {3}, id="row-without-a-station-count"),
        pytest.param(Row(1, FIRST_ROW, EXPORT, DC, 20), {27}, id="station-beyond-the-count"),
    ],
)
def test_stations_a_row_does_not_count_are_never_scaled_silently(
    row: Row, stations: set[int]
) -> None:
    with pytest.raises(ValueError, match="station"):
        dated_facts_in_service(
            (row,), (outage(DAY_ONE, stations=stations),), ZONE, MeasurementBasis.NET_EXPORT
        )


def test_a_panel_total_stays_absolute_under_a_later_larger_row() -> None:
    larger = Row(2, TODAY - 5 * DAY, EXPORT, 150, STATIONS)
    facts = dated_facts_in_service(
        (ROW, larger), (outage(DAY_ONE, panels=120),), ZONE, MeasurementBasis.NET_EXPORT
    )
    assert facts == (DatedFacts(FIRST_ROW, DC, EXPORT), DatedFacts(DAY_ONE, 120, EXPORT))


def test_staggered_reports_of_one_station_count_it_once() -> None:
    facts = dated_facts_in_service(
        (ROW,),
        (
            outage(TODAY - 10 * DAY, stations={12}),
            outage(TODAY - 5 * DAY, TODAY - 2 * DAY, stations={10, 12}),
        ),
        ZONE,
        MeasurementBasis.NET_EXPORT,
    )
    assert facts == (
        DatedFacts(FIRST_ROW, DC, EXPORT),
        DatedFacts(TODAY - 10 * DAY, DC * 27 / 28, EXPORT),
        DatedFacts(TODAY - 5 * DAY, DC * 26 / 28, EXPORT),
        DatedFacts(TODAY - 2 * DAY, DC * 27 / 28, EXPORT),
    )


def test_without_partial_outages_the_facts_are_the_dated_limits() -> None:
    counted = Row(2, TODAY - 30 * DAY, EXPORT, DC, STATIONS)
    assert dated_facts_in_service(
        (Row(1, FIRST_ROW, EXPORT, DC), counted), (), ZONE, MeasurementBasis.NET_EXPORT
    ) == (DatedFacts(FIRST_ROW, DC, EXPORT),)


def test_a_notes_edit_after_a_capacity_correction_keeps_the_panels_in_service(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch)
    created = record_outage(
        site, monkeypatch, MORNING - HOUR, kind="panels", **panels_in_service(DAY_ONE, 120)
    )
    corrected = site.save("correct", entry=1, **period(FIRST_ROW, EXPORT, 126, STATIONS))
    assert corrected.status_code == 200, corrected.content
    edited = site.client.put(
        f"{site.plant_url}outages/{created['id']}/",
        {
            "kind": "panels",
            "title": "Stations out",
            "notes": "Checked on site",
            "expected_revision": 1,
            **panels_in_service(DAY_ONE, 120),
        },
        content_type="application/json",
    )
    assert edited.status_code == 200, edited.content
    rows = capacity_rows(current_capacity(site.plant.pk))
    facts = dated_facts_in_service(
        rows, live_partial_outages(site.plant.pk), ZONE, MeasurementBasis.NET_EXPORT
    )
    assert facts == (DatedFacts(FIRST_ROW, 126, EXPORT), DatedFacts(DAY_ONE, 120, EXPORT))


def test_a_capacity_correction_keeps_a_panel_total_below_its_first_days_panels(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch)
    created = record_outage(
        site, monkeypatch, MORNING - HOUR, kind="panels", **panels_in_service(DAY_ONE, 120)
    )
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    lowered = site.save("correct", entry=1, **period(FIRST_ROW, EXPORT, 110, STATIONS))
    assert refusal(lowered) == (400, "dc_capacity_mw"), lowered.content
    assert "120 MWp" in lowered.json()["message"]
    later = site.save("add", **period(DAY_ONE + 5 * DAY, EXPORT, 110, STATIONS))
    assert later.status_code == 200, later.content
    ended = site.client.post(
        f"{site.plant_url}outages/{created['id']}/resolve/",
        {"expected_revision": 1, "ends_at": midnight(TODAY).isoformat()},
        content_type="application/json",
    )
    assert ended.status_code == 200, ended.content


COUNT_CHANGE = TODAY - 10 * DAY


@pytest.fixture
def recounted_site(monkeypatch: pytest.MonkeyPatch) -> CapacitySite:
    """28 stations from D-60 and 27 from D-10."""
    site = plant_site(
        monkeypatch,
        rows=[
            period(TODAY - 60 * DAY, EXPORT, DC, stations=28),
            period(COUNT_CHANGE, EXPORT, DC, stations=27),
        ],
    )
    monkeypatch.setattr(timezone, "now", lambda: MORNING)
    return site


def test_a_stations_record_lies_on_days_of_one_station_count(
    recounted_site: CapacitySite,
) -> None:
    site = recounted_site
    for back in (None, TODAY - 5 * DAY):
        response = post_outage(site.client, site, **stations_out(TODAY - 20 * DAY, [7], back))
        assert refusal(response) == (400, "ends_at"), response.content
        assert "30 November 2026" in response.json()["message"]
    accepted = post_outage(site.client, site, **stations_out(TODAY - 20 * DAY, [7], COUNT_CHANGE))
    assert accepted.status_code == 201, accepted.content
    assert post_outage(site.client, site, **stations_out(COUNT_CHANGE, [7])).status_code == 201
    widened = site.client.put(
        f"{site.plant_url}outages/{accepted.json()['id']}/",
        {
            "kind": "inverter",
            "title": "Stations out",
            "expected_revision": 1,
            **stations_out(TODAY - 20 * DAY, [7], TODAY - 5 * DAY),
        },
        content_type="application/json",
    )
    assert refusal(widened) == (400, "ends_at"), widened.content


def test_a_stations_record_needs_a_station_count_on_every_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch, rows=[period(FIRST_ROW, EXPORT, DC)])
    response = post_outage(site.client, site, **stations_out(TODAY - 20 * DAY, [7]))
    assert refusal(response) == (400, "stations_out"), response.content
    assert "No number of inverter stations" in response.json()["message"]


@pytest.mark.parametrize(
    ("values", "field"),
    [
        pytest.param(stations_out(DAY_ONE, [29]), "stations_out", id="station-above-count"),
        pytest.param(panels_in_service(DAY_ONE, 0), "available_dc_mw", id="no-panels"),
        pytest.param(panels_in_service(DAY_ONE, DC), "available_dc_mw", id="all-panels"),
        pytest.param(
            {
                **stations_out(TODAY + DAY, [3], TODAY + 2 * DAY),
                "starts_at": (midnight(TODAY + DAY) + timedelta(hours=10, minutes=30)).isoformat(),
            },
            "starts_at",
            id="future-start-not-whole-hour",
        ),
        pytest.param(
            {
                **panels_in_service(DAY_ONE, 100),
                "ends_at": (midnight(TODAY + DAY) + timedelta(hours=11, minutes=30)).isoformat(),
            },
            "ends_at",
            id="future-end-not-whole-hour",
        ),
        pytest.param(
            stations_out(FIRST_ROW - DAY, [3]), "starts_at", id="before-the-capacity-list"
        ),
        pytest.param(
            {"effect": "reduced_capacity", "starts_at": midnight(DAY_ONE).isoformat()},
            "available_dc_mw",
            id="panel-total-missing",
        ),
    ],
)
def test_a_partial_record_outside_the_plant_is_refused_with_its_field(
    monkeypatch: pytest.MonkeyPatch, values: dict[str, Any], field: str
) -> None:
    site = plant_site(monkeypatch)
    response = post_outage(site.client, site, **values)
    assert refusal(response) == (400, field), response.content
    assert not PlantIncident.objects.filter(plant=site.plant).exists()


def test_no_station_count_or_first_row_changes_under_a_stations_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch)
    created = post_outage(site.client, site, **stations_out(DAY_ONE, [3]))
    assert created.status_code == 201, created.content
    for operation, row, field in (
        ("correct", period(FIRST_ROW, EXPORT, DC, 27), "inverter_station_count"),
        ("correct", period(FIRST_ROW, EXPORT, DC), "inverter_station_count"),
        ("add", period(TODAY + 5 * DAY, EXPORT, DC, 20), "inverter_station_count"),
        ("correct", period(DAY_ONE + DAY, EXPORT, DC, STATIONS), "first_day"),
    ):
        entry = {"entry": 1} if operation == "correct" else {}
        response = site.save(operation, **entry, **row)
        assert refusal(response) == (400, field), response.content
    assert len(capacity_rows(current_capacity(site.plant.pk))) == 1
    panels = site.save("correct", entry=1, **period(FIRST_ROW, EXPORT, 131, STATIONS))
    assert panels.status_code == 200, panels.content


def test_a_day_without_panels_in_service_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    site = plant_site(monkeypatch, rows=[period(FIRST_ROW, EXPORT, 1e-323, stations=STATIONS)])
    response = post_outage(site.client, site, **stations_out(DAY_ONE, list(range(1, 28))))
    assert refusal(response) == (400, "stations_out"), response.content


def test_every_station_out_on_one_day_is_refused_and_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch)
    first = post_outage(site.client, site, **stations_out(DAY_ONE, list(range(1, 15))))
    assert first.status_code == 201, first.content
    response = post_outage(
        site.client, site, **stations_out(DAY_ONE + 2 * DAY, list(range(15, 29)))
    )
    assert refusal(response) == (400, "stations_out"), response.content
    assert "Every station would be out on 12 November 2026" in response.json()["message"]


def test_partial_records_overlap_each_other_and_stops_while_stops_do_not_overlap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    site = plant_site(monkeypatch)
    for values in (
        stations_out(DAY_ONE, [3]),
        stations_out(DAY_ONE, [3, 4]),
        panels_in_service(DAY_ONE, 120),
        {"effect": "plant_stopped", "starts_at": (midnight(DAY_ONE) + 9 * HOUR).isoformat()},
    ):
        response = post_outage(site.client, site, **values)
        assert response.status_code == 201, response.content
    unknown = post_outage(
        site.client,
        site,
        effect="unknown",
        starts_at=(midnight(DAY_ONE) + 10 * HOUR).isoformat(),
    )
    assert unknown.status_code == 400
    assert unknown.json()["code"] == "incident_overlap"
    stored = select_incidents(site.plant.pk, midnight(DAY_ONE), midnight(TODAY), MORNING)
    assert len(stored) == 4


def test_concurrent_stations_records_never_leave_every_station_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A workspace has one administrator, here in two sessions."""
    site = plant_site(monkeypatch)
    barrier = Barrier(2)

    def record(numbers: list[int]) -> int:
        close_old_connections()
        client = Client()
        client.force_login(site.system.member)
        barrier.wait()
        try:
            return int(post_outage(client, site, **stations_out(DAY_ONE, numbers)).status_code)
        finally:
            connection.close()

    with ThreadPoolExecutor(max_workers=2) as executor:
        codes = sorted(executor.map(record, [list(range(1, 15)), list(range(15, 29))]))
    assert codes == [201, 400]
    assert PlantIncident.objects.filter(plant=site.plant).count() == 1


def test_capacity_timeline_slices_rejects_invalid_or_early_bounds() -> None:
    row = Row(1, DAY_ONE, EXPORT, DC, STATIONS)
    timeline = capacity_timeline((row,), (), ZONE)
    start = midnight(DAY_ONE)
    with pytest.raises(ValueError, match="follow start"):
        timeline.slices(start, start)
    with pytest.raises(ValueError, match="starts after"):
        timeline.slices(start - timedelta(hours=1), start)
