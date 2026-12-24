import logging
import re
from collections import Counter
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import AbstractContextManager
from copy import deepcopy
from datetime import UTC, date, datetime, timedelta
from threading import Event
from time import perf_counter
from typing import Any, cast

import pytest
from django.conf import settings
from django.contrib.auth.models import User
from django.db import connection
from django.http import HttpResponseBase
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from pyracast.accounts.audit import logger as security_logger
from pyracast.accounts.authorization import Member
from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.connections.models import SiteBinding
from pyracast.errors import DomainError, ErrorCode
from pyracast.forecasts.models import ForecastSnapshot
from pyracast.irradiance import local_day_bounds
from pyracast.plants.capacity import Values
from pyracast.plants.history import day_outlook
from pyracast.plants.models import (
    Plant,
    PlantConfiguration,
    ProductionObservation,
)
from pyracast.plants.operations import create_plant
from pyracast.plants.parameters import PlantParameters
from pyracast.plants.plant_days import plant_days
from pyracast.regions.models import Region
from pyracast.regions.operations import submit_region
from tests.support.domain import NOW, System, plant_today
from tests.support.incident_calibration import incident
from tests.support.invariants import stored_again
from tests.support.plant_operations import make_plant, publish_snapshot, snapshot_for
from tests.support.production_changes import provider
from tests.support.provisional_measurements import DAY as PROVISIONAL_DAY
from tests.support.provisional_measurements import acquisition
from tests.support.series_reads import SeriesReads, add_method_history, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

TODAY = date(2026, 11, 9)
FAULTS = "pyracast.forecasts.faults"
MISSING = object()
ANSWER = {
    "tenant_id",
    "workspace_name",
    "region_id",
    "plant_id",
    "name",
    "today",
    "timezone",
    "display_units",
    "forecast",
    "production",
}
DISPLAY_UNITS = {
    "regime",
    "energy",
    "power",
    "dc_power",
    "ac_power",
    "scale",
    "summary_step",
    "summary_decimals",
    "hourly_step",
    "hourly_decimals",
}
FORECAST_BASIS = {
    "panel_capacity_mwp",
    "limit_mw",
    "limit_kind",
    "measurement_basis",
    "history_from",
    "history_through",
    "meter_days",
    "configuration_assumed",
    "simulated",
    "latest_usable_production_day",
}
FORECAST_DAY = {
    "forecast_basis",
    "assumed_state",
    "provisional_record_days",
    "date",
    "timezone",
    "daylight_windows",
    "freshness",
    "stale_reason",
    "unavailable_reason",
    "issue",
    "rule",
    "total_mwh",
    "partial",
    "affected",
    "rows",
    "updated_at",
}
FORECAST_ROW = {"start", "end", "mwh", "affected_mwh"}
PRODUCTION_DAY = {"date", "timezone", "daylight_windows", "total_mwh", "complete", "rows"}
PRODUCTION_ROW = {"start", "end", "mwh", "quality", "source", "provisional"}


def plant_path(system: System, plant: Plant, endpoint: str = "days") -> str:
    return (
        f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}/{endpoint}/"
    )


def client_for(user: User) -> Client:
    client = Client()
    client.force_login(user)
    return client


def viewer_of(system: System) -> User:
    viewer = User.objects.create(username="viewer")
    Membership.objects.create(user=viewer, tenant=system.tenant, role=WorkspaceRole.VIEWER)
    return viewer


def days_of(system: System, plant: Plant) -> dict[str, Any]:
    response = client_for(system.member).get(plant_path(system, plant))
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def by_date(days: list[dict[str, Any]]) -> dict[date, dict[str, Any]]:
    return {date.fromisoformat(day["date"]): day for day in days}


def forecast_read(client: Client, system: System, plant: Plant, day: date) -> dict[str, Any]:
    response = client.get(
        plant_path(system, plant, "forecast"),
        {"date": day.isoformat(), "resolution_minutes": "60"},
    )
    assert response.status_code == 200, response.content
    return cast(dict[str, Any], response.json())


def screen_energy(result: dict[str, Any]) -> tuple[float | None, bool]:
    daylight = result.get("daylight")
    summary = daylight if daylight is not None else result
    partial = summary.get("complete") is not True and (daylight or {}).get("status") != (
        "polar_night"
    )
    if partial and summary.get("coverage_fraction") == 0:
        return None, partial
    return summary.get("partial_energy_mwh" if partial else "energy_mwh"), partial


def reduced_forecast(read: dict[str, Any]) -> dict[str, Any]:
    result, scenario = read["result"], read["outage_scenario"]
    issue = read["issue"]
    windows = ((result or {}).get("daylight") or {}).get("windows")
    total, partial = screen_energy(result) if result else (None, False)
    affected_rows = {
        row["start"]: row["energy_mwh"]
        for row in (scenario or {}).get("result", {}).get("intervals", [])
    }
    rows = [
        {
            "start": row["start"],
            "end": row["end"],
            "mwh": row["energy_mwh"],
            "affected_mwh": affected_rows.get(row["start"]),
        }
        for row in (result or {}).get("intervals", [])
    ]
    return {
        "date": read["date"],
        "provisional_record_days": read["provisional_record_days"],
        "timezone": read["timezone"],
        "daylight_windows": [
            {"starts_at": window["start"], "ends_at": window["end"]} for window in windows
        ]
        if windows is not None
        else None,
        "freshness": read["freshness"],
        "stale_reason": read["stale_reason"],
        "unavailable_reason": read["unavailable_reason"],
        "issue": issue,
        "assumed_state": read["assumed_state"],
        "forecast_basis": read["forecast_basis"],
        "rule": read["selection"]["rule"] if issue is not None else None,
        "total_mwh": total,
        "partial": partial,
        "affected": None
        if scenario is None
        else dict(
            zip(("total_mwh", "partial"), screen_energy(scenario["result"]), strict=True),
            status=scenario["status"],
        ),
        "rows": rows
        if any(row["mwh"] is not None or row["affected_mwh"] is not None for row in rows)
        else [],
        "updated_at": read["forecast_update"]["updated_at"]
        if read["freshness"] != "archived"
        else None,
    }


def same_instants(answer: dict[str, Any]) -> dict[str, Any]:
    return {
        **answer,
        "daylight_windows": window_instants(answer["daylight_windows"]),
        "rows": [
            {**row, "start": _instant(row["start"]), "end": _instant(row["end"])}
            for row in answer["rows"]
        ],
    }


def _instant(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value is not None else None


def window_instants(windows: list[dict[str, str]] | None) -> list[dict[str, datetime]] | None:
    if windows is None:
        return None
    return [{key: datetime.fromisoformat(value) for key, value in row.items()} for row in windows]


def forecast_window(system: System) -> None:
    """A forecast saved before sunrise for the 7 past days and one for today and the 14 after."""
    for offset in range(-7, 0):
        saved_before_sunrise(system, TODAY + timedelta(days=offset))
    for offset in range(15):
        publish_snapshot(
            snapshot_for(
                system, TODAY + timedelta(days=offset), collected_at=NOW - timedelta(hours=1)
            )
        )


def saved_before_sunrise(
    system: System, day: date, *, power_kw: float = 0.3, minutes: int = 0
) -> ForecastSnapshot:
    start, _ = local_day_bounds(day, system.binding.timezone)
    return publish_snapshot(
        snapshot_for(
            system,
            day,
            power_kw=power_kw,
            collected_at=start - timedelta(hours=3, minutes=minutes),
        )
    )


def metered(
    system: System,
    plant: Plant,
    day: date,
    *,
    minutes: int = 60,
    hours: int | None = None,
    mwh: float | None = None,
) -> None:
    start, end = local_day_bounds(day, system.binding.timezone)
    stop = end if hours is None else start + timedelta(hours=hours)
    step = timedelta(minutes=minutes)
    configuration = plant.current_configuration
    assert configuration is not None
    rows = []
    while start < stop:
        rows.append(
            ProductionObservation(
                plant=plant,
                configuration=configuration,
                measurement_basis=configuration.measurement_basis,
                starts_at=start,
                ends_at=start + step,
                energy_mwh=minutes / 6 if mwh is None else mwh,
                source="meter",
                recorded_by=system.member,
            )
        )
        start += step
    ProductionObservation.objects.bulk_create(rows)


def keys(value: object) -> set[str]:
    if isinstance(value, dict):
        return set(value) | {key for item in value.values() for key in keys(item)}
    if isinstance(value, list):
        return {key for item in value for key in keys(item)}
    return set()


@pytest.mark.parametrize(
    ("now", "today"),
    [
        (datetime(2026, 11, 9, 20, 59, 59, tzinfo=UTC), date(2026, 11, 9)),
        (datetime(2026, 11, 9, 21, tzinfo=UTC), date(2026, 11, 10)),
    ],
    ids=["before-local-midnight", "after-local-midnight"],
)
def test_the_window_is_counted_in_plant_days_across_midnight(
    monkeypatch: pytest.MonkeyPatch, now: datetime, today: date
) -> None:
    system, plant = make_plant(monkeypatch)
    monkeypatch.setattr(timezone, "now", lambda: now)
    body = days_of(system, plant)
    assert set(body) == ANSWER
    assert body["tenant_id"] == system.tenant.pk
    assert body["workspace_name"] == system.tenant.name
    assert body["region_id"] == system.region.pk
    assert body["plant_id"] == plant.pk
    assert body["name"] == "Plant"
    assert body["today"] == today.isoformat()
    assert body["timezone"] == "Europe/Istanbul"
    assert [day["date"] for day in body["forecast"]] == [
        (today + timedelta(days=offset)).isoformat() for offset in range(-7, 3)
    ]
    assert [day["date"] for day in body["production"]] == [
        (today - timedelta(days=offset)).isoformat() for offset in range(30, 0, -1)
    ]
    assert {day["timezone"] for day in body["forecast"] + body["production"]} == {"Europe/Istanbul"}
    assert all(set(day) == FORECAST_DAY for day in body["forecast"])
    assert all(set(day) == PRODUCTION_DAY for day in body["production"])


def clock_passing_midnight_at_the_first_forecast_query(
    monkeypatch: pytest.MonkeyPatch, before: datetime, after: datetime
) -> tuple[list[datetime], AbstractContextManager[None]]:
    moment = [before]

    def advance(execute: Callable[..., Any], sql: str, *args: Any) -> Any:
        if 'FROM "plants_methodissue"' in sql:
            moment[0] = after
        return execute(sql, *args)

    monkeypatch.setattr(timezone, "now", lambda: moment[0])
    return moment, connection.execute_wrapper(advance)


def test_a_read_during_which_local_midnight_passes_answers_every_day_as_at_its_start(
    monkeypatch: pytest.MonkeyPatch,
    series_reads: SeriesReads,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    series_reads.issue(0)
    for offset in range(1, 31):
        metered(system, plant, TODAY - timedelta(days=offset))
    before = datetime(2026, 11, 9, 20, 59, 59, tzinfo=UTC)
    monkeypatch.setattr(timezone, "now", lambda: before)
    at_start = days_of(system, plant)
    moment, passing = clock_passing_midnight_at_the_first_forecast_query(
        monkeypatch, before, before + timedelta(seconds=2)
    )
    with passing:
        during = days_of(system, plant)
    assert moment == [before + timedelta(seconds=2)]
    assert during["today"] == TODAY.isoformat()
    assert by_date(during["forecast"])[TODAY]["issue"] is not None
    assert during == at_start


@pytest.mark.parametrize(("day", "hours"), [(date(2026, 3, 29), 23), (date(2026, 10, 25), 25)])
def test_a_daylight_saving_day_has_one_row_per_local_hour(
    monkeypatch: pytest.MonkeyPatch, series_reads: SeriesReads, day: date, hours: int
) -> None:
    system, plant = series_reads.system, series_reads.plant
    Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    SiteBinding.objects.filter(pk=system.binding.pk).update(timezone="Europe/Berlin")
    system.binding.timezone = "Europe/Berlin"
    PlantConfiguration.objects.filter(plant=plant).update(
        created_at=datetime(2025, 6, 1, tzinfo=UTC), timezone="Europe/Berlin"
    )
    plant.refresh_from_db()
    start, end = local_day_bounds(day, "Europe/Berlin")
    monkeypatch.setattr(timezone, "now", lambda: end + timedelta(hours=12))
    offset = (day - local_day(0)).days
    series_reads.issue(offset)
    metered(system, plant, day)
    body = days_of(system, plant)
    assert body["today"] == (day + timedelta(days=1)).isoformat()
    forecast = by_date(body["forecast"])[day]
    production = by_date(body["production"])[day]
    for rows in (forecast["rows"], production["rows"]):
        assert len(rows) == hours
        assert datetime.fromisoformat(rows[0]["start"]) == start
        assert datetime.fromisoformat(rows[-1]["end"]) == end
    assert forecast["timezone"] == production["timezone"] == "Europe/Berlin"
    [light] = forecast["daylight_windows"]
    assert (
        start
        < datetime.fromisoformat(light["starts_at"])
        < datetime.fromisoformat(light["ends_at"])
        < end
    )
    assert forecast["daylight_windows"] == production["daylight_windows"]
    assert production["complete"] is True
    assert production["total_mwh"] == pytest.approx(hours * 10)
    client = client_for(system.member)
    read = forecast_read(client, system, plant, day)
    assert same_instants(forecast) == same_instants(reduced_forecast(read))
    native = native_production_day(client, system, plant, day)
    assert production_with_instants(production) == native


def each_forecast_day_is_its_read(
    client: Client, system: System, plant: Plant, body: dict[str, Any]
) -> None:
    for day in body["forecast"]:
        read = forecast_read(client, system, plant, date.fromisoformat(day["date"]))
        assert same_instants(day) == same_instants(reduced_forecast(read))


def test_a_partial_forecast_without_daylight_coverage_has_no_saved_total(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(1)
    assert issue.payloads is not None
    issue.payloads["60"]["daylight"].update(
        complete=False, coverage_fraction=0, energy_mwh=None, partial_energy_mwh=0
    )
    stored_again(issue)

    day = by_date(series_reads.read("days")["forecast"])[local_day(1)]
    assert day["total_mwh"] is None
    assert day["partial"] is True
    forecast = series_reads.forecast(1)
    assert same_instants(day) == same_instants(reduced_forecast(forecast))


def test_each_forecast_day_is_the_reduced_automatic_forecast_read(
    series_reads: SeriesReads,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    for offset in range(-7, 3):
        series_reads.issue(offset)
    body = days_of(system, plant)
    each_forecast_day_is_its_read(client_for(system.member), system, plant, body)
    assert all(day["rows"] and day["total_mwh"] is not None for day in body["forecast"])
    assert all(len(day["rows"]) == 24 for day in body["forecast"])
    assert all(day["affected"] is None for day in body["forecast"])


def test_a_plant_without_a_configuration_answers_each_day_as_its_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    forecast_window(system)
    Plant.objects.filter(pk=plant.pk).update(current_configuration=None)
    PlantConfiguration.objects.filter(plant=plant).update(created_at=NOW + timedelta(days=3))
    body = days_of(system, plant)
    client = client_for(system.member)
    each_forecast_day_is_its_read(client, system, plant, body)
    each_production_day_is_its_native_read(client, system, plant, body)
    assert {day["unavailable_reason"] for day in body["forecast"][7:]} == {
        "configuration_unavailable"
    }
    assert all(day["rows"] == [] for day in body["forecast"][7:] + body["production"])


@pytest.mark.parametrize(
    ("caps", "status"),
    [({"effect": "plant_stopped"}, "estimated"), ({"effect": "unknown"}, "unknown_impact")],
    ids=["estimated", "unknown-impact"],
)
def test_an_outage_day_carries_its_affected_figures(
    series_reads: SeriesReads, caps: dict[str, Any], status: str
) -> None:
    system, plant = series_reads.system, series_reads.plant
    start, _ = local_day_bounds(TODAY, system.binding.timezone)
    series_reads.issue(0)
    series_reads.issue(-2)
    incident(system, plant, start + timedelta(hours=9, minutes=15), None, **caps)
    days = by_date(days_of(system, plant)["forecast"])
    outage = days[TODAY]
    read = forecast_read(client_for(system.member), system, plant, TODAY)
    assert read["outage_scenario"]["status"] == status
    assert same_instants(outage) == same_instants(reduced_forecast(read))
    assert outage["affected"]["status"] == status
    affected = [row["affected_mwh"] for row in outage["rows"]]
    assert outage["affected"]["partial"] is (status == "unknown_impact")
    assert outage["affected"]["total_mwh"] < outage["total_mwh"]
    if status == "estimated":
        assert affected[9] < outage["rows"][9]["mwh"]
    else:
        assert affected[10] is None
    assert days[TODAY - timedelta(days=2)]["affected"] is None
    assert {row["affected_mwh"] for row in days[TODAY - timedelta(days=2)]["rows"]} == {None}


def test_a_refused_or_empty_day_carries_its_reason_without_rows(
    series_reads: SeriesReads,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    series_reads.issue(0, damage=True)
    client = client_for(system.member)
    refusal = client.get(
        plant_path(system, plant, "forecast"),
        {"date": TODAY.isoformat(), "resolution_minutes": "60"},
    )
    assert refusal.status_code == 400
    assert refusal.json()["code"] == "calculation_out_of_range"
    days = by_date(days_of(system, plant)["forecast"])
    empty_past, empty_future = days[TODAY - timedelta(days=2)], days[TODAY + timedelta(days=1)]
    assert days[TODAY] == {
        "date": TODAY.isoformat(),
        "timezone": "Europe/Istanbul",
        "freshness": "missing",
        "stale_reason": None,
        "unavailable_reason": "calculation_out_of_range",
        "daylight_windows": None,
        "issue": None,
        "assumed_state": None,
        "provisional_record_days": None,
        "forecast_basis": None,
        "rule": None,
        "total_mwh": None,
        "partial": False,
        "affected": None,
        "rows": [],
        "updated_at": None,
    }
    assert empty_past["unavailable_reason"] == "forecast_unavailable"
    assert empty_future["unavailable_reason"] == "forecast_unavailable"
    for day in (empty_past, empty_future):
        assert day["rows"] == []
        assert day["total_mwh"] is None
        forecast = forecast_read(client, system, plant, date.fromisoformat(day["date"]))
        assert day == same_instants(reduced_forecast(forecast))


@pytest.mark.parametrize(("windows", "shown"), [(None, None), ([], [])], ids=["absent", "empty"])
def test_a_day_keeps_its_figures_without_daylight_windows(
    series_reads: SeriesReads, windows: list[object] | None, shown: list[object] | None
) -> None:
    issue = series_reads.issue(0)
    before = by_date(series_reads.read("days")["forecast"])[TODAY]
    assert before["daylight_windows"]
    assert before["total_mwh"] > 0
    assert before["rows"]
    assert issue.payloads is not None
    daylight = issue.payloads["60"]["daylight"]
    if windows is None:
        del daylight["windows"]
    else:
        daylight["windows"] = windows
    stored_again(issue)

    after = by_date(series_reads.read("days")["forecast"])[TODAY]

    assert after == before | {"daylight_windows": shown}


@pytest.mark.parametrize(
    ("damage", "fault"),
    [
        ("malformed", "ValueError"),
        ("2026-11-09T06:00:00", "ValueError"),
        ("0001-01-01T00:00:00+23:59", "OverflowError"),
        ("reversed", "ValueError"),
        ("empty", "ValueError"),
    ],
)
def test_a_day_with_damaged_daylight_windows_is_refused(
    series_reads: SeriesReads, damage: str, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    issue = series_reads.issue(0)
    before = series_reads.read("days")
    assert by_date(before["forecast"])[TODAY]["daylight_windows"]
    assert issue.payloads is not None
    [window, *_] = issue.payloads["60"]["daylight"]["windows"]
    match damage:
        case "reversed":
            window["start"], window["end"] = window["end"], window["start"]
        case "empty":
            window["end"] = window["start"]
        case _:
            window["start"] = damage
    stored_again(issue)

    with caplog.at_level(logging.WARNING, logger=FAULTS):
        after = by_date(series_reads.read("days")["forecast"])[TODAY]

    assert after["unavailable_reason"] == "calculation_out_of_range"
    assert after["daylight_windows"] is None
    assert after["issue"] is None
    assert after["total_mwh"] is None
    assert after["rows"] == []
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if record.name == FAULTS
    ] == [f"method_issue:{issue.pk} error={fault}"]


def test_an_unknown_outage_over_all_daylight_has_no_affected_total(
    series_reads: SeriesReads,
) -> None:
    series_reads.issue(0)
    series_reads.outage("unknown")

    day = by_date(series_reads.read("days")["forecast"])[TODAY]

    assert day["total_mwh"] > 0
    assert day["affected"] == {"status": "unknown_impact", "total_mwh": None, "partial": True}
    assert {row["affected_mwh"] for row in day["rows"]} == {None}


def test_a_day_without_interval_energy_has_no_rows(series_reads: SeriesReads) -> None:
    issue = series_reads.issue(-1)
    assert issue.payloads is not None
    for interval in issue.payloads["60"]["intervals"]:
        interval["energy_mwh"] = None
    stored_again(issue)

    day = by_date(series_reads.read("days")["forecast"])[local_day(-1)]

    assert day["issue"] is not None
    assert day["rows"] == []


def failing_on(monkeypatch: pytest.MonkeyPatch, day: date, error: Exception) -> None:
    def failing(
        plant: Plant,
        target_date: date,
        now: datetime,
        **options: Any,
    ) -> dict[str, object]:
        if target_date == day:
            raise error
        return day_outlook(plant, target_date, now, **options)

    monkeypatch.setattr("pyracast.plants.plant_days.day_outlook", failing)


def defect_logged(caplog: pytest.LogCaptureFixture, key: str) -> None:
    [logged] = [record for record in caplog.records if record.name == "pyracast.api"]
    assert logged.exc_info is not None
    error = logged.exc_info[1]
    assert isinstance(error, KeyError)
    assert error.args == (key,)
    formatted = logging.Formatter().format(logged)
    assert "Traceback" in formatted


STORED_TEXT = "09.11.2026 09:15"


def test_a_meter_value_beyond_a_float_is_a_missing_hour_of_its_day(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    configuration = plant.current_configuration
    assert configuration is not None
    snapshot = acquisition((configuration, provider(system, plant)))
    before = days_of(system, plant)
    readings = deepcopy(snapshot.readings)
    readings[5]["total_mwh"] = 10**400
    stored_again(snapshot, readings=readings)
    after = days_of(system, plant)
    damaged = by_date(after["production"])[PROVISIONAL_DAY]
    native = native_production_day(client_for(system.member), system, plant, PROVISIONAL_DAY)
    assert production_with_instants(damaged) == native
    untouched = by_date(before["production"])[PROVISIONAL_DAY]
    assert damaged["complete"] is False
    assert damaged["rows"][5]["mwh"] is None
    assert [row for index, row in enumerate(damaged["rows"]) if index != 5] == [
        row for index, row in enumerate(untouched["rows"]) if index != 5
    ]
    assert [day for day in after["production"] if day["date"] != PROVISIONAL_DAY.isoformat()] == [
        day for day in before["production"] if day["date"] != PROVISIONAL_DAY.isoformat()
    ]
    assert after["forecast"] == before["forecast"]


def test_an_outage_revision_without_a_start_refuses_only_the_days_it_can_reach(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    system, plant = make_plant(monkeypatch)
    forecast_window(system)
    for offset in range(1, 31):
        metered(system, plant, TODAY - timedelta(days=offset))
    zone = system.binding.timezone
    ended = TODAY - timedelta(days=20)
    old_start, _ = local_day_bounds(TODAY - timedelta(days=60), zone)
    start, _ = local_day_bounds(ended, zone)
    old = incident(system, plant, old_start + timedelta(hours=9), old_start + timedelta(hours=15))
    reaching = incident(system, plant, start + timedelta(hours=9), start + timedelta(hours=15))
    before = days_of(system, plant)
    for outage in (old, reaching):
        revision = outage.revisions.get()
        recorded = dict(revision.snapshot)
        del recorded["starts_at"]
        stored_again(revision, snapshot=recorded)
    with caplog.at_level(logging.WARNING, logger=FAULTS):
        after = days_of(system, plant)
    assert after["forecast"] == before["forecast"]
    for answered, earlier in zip(after["production"], before["production"], strict=True):
        if date.fromisoformat(answered["date"]) > ended:
            assert answered == earlier
        else:
            assert answered == {
                "date": answered["date"],
                "timezone": "Europe/Istanbul",
                "daylight_windows": None,
                "total_mwh": None,
                "complete": False,
                "rows": [],
            }
    warnings = [record.getMessage() for record in caplog.records if record.name == FAULTS]
    first = TODAY - timedelta(days=30)
    assert sorted(re.findall(r"day=(\S+)", "\n".join(warnings))) == [
        (first + timedelta(days=offset)).isoformat() for offset in range((ended - first).days + 1)
    ]
    revision_id = reaching.revisions.get().pk
    assert all(f"record=incident_revision:{revision_id} error=KeyError" in w for w in warnings)
    client = client_for(system.member)
    reached = client.get(
        plant_path(system, plant, "production"),
        {"start_date": ended.isoformat(), "end_date": ended.isoformat()},
    )
    assert reached.status_code == 400, reached.content
    assert reached.json()["code"] == "calculation_out_of_range"
    later = TODAY - timedelta(days=1)
    native = native_production_day(client, system, plant, later)
    assert native == production_with_instants(by_date(after["production"])[later])


def test_a_refused_production_day_carries_the_timezone_of_the_answered_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    for offset in range(1, 31):
        metered(system, plant, TODAY - timedelta(days=offset))
    ended = TODAY - timedelta(days=20)
    start, _ = local_day_bounds(ended, system.binding.timezone)
    outage = incident(system, plant, start + timedelta(hours=9), start + timedelta(hours=15))
    revision = outage.revisions.get()
    recorded = dict(revision.snapshot)
    del recorded["starts_at"]
    stored_again(revision, snapshot=recorded)
    Region.objects.filter(pk=system.region.pk).update(timezone="Europe/Berlin")
    production = by_date(days_of(system, plant)["production"])
    refused, answered = production[ended], production[TODAY - timedelta(days=1)]
    assert refused["rows"] == []
    assert refused["total_mwh"] is None
    assert answered["rows"]
    assert refused["timezone"] == answered["timezone"] == system.binding.timezone


def test_a_programming_error_inside_a_day_fails_the_read_without_a_damage_warning(
    monkeypatch: pytest.MonkeyPatch, pyracast_logs: pytest.LogCaptureFixture
) -> None:
    system, plant = make_plant(monkeypatch)
    forecast_window(system)

    failing_on(monkeypatch, TODAY, KeyError("energy_mwh"))
    client = Client(raise_request_exception=False)
    client.force_login(system.member)
    answer = client.get(plant_path(system, plant))
    assert answer.status_code == 500
    assert answer.json()["code"] == "server_error"
    assert [record for record in pyracast_logs.records if record.name == FAULTS] == []
    defect_logged(pyracast_logs, "energy_mwh")


@pytest.mark.parametrize(
    ("error", "status", "code"),
    [
        (RuntimeError("defect"), 500, "server_error"),
        (DomainError(ErrorCode.DATE_OUT_OF_RANGE), 400, "date_out_of_range"),
    ],
    ids=["defect", "other-refusal"],
)
def test_any_other_failure_of_a_day_fails_the_read(
    monkeypatch: pytest.MonkeyPatch, error: Exception, status: int, code: str
) -> None:
    system, plant = make_plant(monkeypatch)
    failing_on(monkeypatch, TODAY, error)
    client = Client(raise_request_exception=False)
    client.force_login(system.member)
    answer = client.get(plant_path(system, plant))
    assert answer.status_code == status
    assert answer.json()["code"] == code


def reduced_production(read: dict[str, Any]) -> list[dict[str, Any]]:
    days = []
    for day in read["days"]:
        start, end = local_day_bounds(date.fromisoformat(day["date"]), read["timezone"])
        rows = [
            {
                "start": _instant(row["starts_at"]),
                "end": _instant(row["ends_at"]),
                **{
                    name: (row["effective"] or {}).get(key)
                    for name, key in (
                        ("mwh", "energy_mwh"),
                        ("quality", "quality"),
                        ("source", "source"),
                        ("provisional", "provisional"),
                    )
                },
            }
            for row in read["intervals"]
            if start <= datetime.fromisoformat(row["starts_at"]) < end
        ]
        days.append(
            {
                "date": day["date"],
                "timezone": read["timezone"],
                "daylight_windows": window_instants(day["daylight_windows"]),
                "total_mwh": day["total_mwh"],
                "complete": day["complete"],
                "rows": rows if any(row["mwh"] is not None for row in rows) else [],
            }
        )
    return days


def production_with_instants(day: dict[str, Any]) -> dict[str, Any]:
    return {
        **day,
        "daylight_windows": window_instants(day["daylight_windows"]),
        "rows": [
            {**row, "start": _instant(row["start"]), "end": _instant(row["end"])}
            for row in day["rows"]
        ],
    }


def native_production_day(
    client: Client, system: System, plant: Plant, day: date
) -> dict[str, Any]:
    read = client.get(
        plant_path(system, plant, "production"),
        {"start_date": day.isoformat(), "end_date": day.isoformat(), "native_intervals": "true"},
    )
    assert read.status_code == 200, read.content
    [reduced] = reduced_production(read.json())
    return reduced


def each_production_day_is_its_native_read(
    client: Client, system: System, plant: Plant, body: dict[str, Any]
) -> None:
    for day in body["production"]:
        native = native_production_day(client, system, plant, date.fromisoformat(day["date"]))
        assert production_with_instants(day) == native


def test_a_26_hour_day_answers_all_52_half_hourly_rows_of_its_native_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    zone, day = "Antarctica/Troll", date(2026, 10, 25)
    Region.objects.filter(pk=system.region.pk).update(timezone=zone)
    SiteBinding.objects.filter(pk=system.binding.pk).update(timezone=zone)
    system.binding.timezone = zone
    PlantConfiguration.objects.filter(plant=plant).update(timezone=zone)
    start, end = local_day_bounds(day, zone)
    assert end - start == timedelta(hours=26)
    monkeypatch.setattr(timezone, "now", lambda: end + timedelta(hours=12))
    metered(system, plant, day, minutes=30)
    production = by_date(days_of(system, plant)["production"])[day]
    assert len(production["rows"]) == 52
    assert {row["mwh"] for row in production["rows"]} == {5}
    assert production["complete"] is True
    native = native_production_day(client_for(system.member), system, plant, day)
    assert production_with_instants(production) == native


def test_production_days_are_the_reduced_native_production_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    complete, partial, empty, zero, before_midnight, after_midnight = (
        TODAY - timedelta(days=offset) for offset in (1, 2, 3, 4, 6, 5)
    )
    metered(system, plant, complete)
    metered(system, plant, partial, minutes=30, hours=8)
    metered(system, plant, zero, mwh=0)
    configuration = plant.current_configuration
    assert configuration is not None
    _, midnight = local_day_bounds(before_midnight, system.binding.timezone)
    ProductionObservation.objects.create(
        plant=plant,
        configuration=configuration,
        measurement_basis=configuration.measurement_basis,
        starts_at=midnight - timedelta(minutes=30),
        ends_at=midnight + timedelta(minutes=30),
        energy_mwh=5,
        source="meter",
        recorded_by=system.member,
    )
    acquisition((configuration, provider(system, plant)))
    body = days_of(system, plant)
    each_production_day_is_its_native_read(client_for(system.member), system, plant, body)
    days = by_date(body["production"])
    assert days[zero]["complete"] is True
    assert days[zero]["total_mwh"] == 0
    assert {row["mwh"] for row in days[zero]["rows"]} == {0}
    assert len(days[zero]["rows"]) == 24
    for day in (before_midnight, after_midnight):
        assert days[day]["rows"] == []
        assert days[day]["total_mwh"] is None
    assert days[complete]["complete"] is True
    assert days[complete]["total_mwh"] == pytest.approx(240)
    assert {
        (row["quality"], row["source"], row["provisional"]) for row in days[complete]["rows"]
    } == {("valid", "meter", False)}
    assert days[partial]["complete"] is False
    assert days[partial]["total_mwh"] is None
    assert len(days[partial]["rows"]) == 16 + 16
    assert {row["mwh"] for row in days[partial]["rows"][16:]} == {None}
    assert {
        (row["quality"], row["source"], row["provisional"]) for row in days[partial]["rows"][16:]
    } == {(None, None, None)}
    assert days[empty]["rows"] == []
    assert days[empty]["total_mwh"] is None
    assert days[empty]["complete"] is False
    assert days[empty]["daylight_windows"]
    provisional = days[PROVISIONAL_DAY]
    assert provisional["complete"] is True
    assert len(provisional["rows"]) == 24
    assert {row["provisional"] for row in provisional["rows"]} == {True}


def test_members_get_one_answer_without_configuration_calibration_or_snapshot_ids(
    series_reads: SeriesReads,
) -> None:
    system, plant = series_reads.system, series_reads.plant
    series_reads.issue(0)
    metered(system, plant, TODAY - timedelta(days=1))
    start, _ = local_day_bounds(TODAY, system.binding.timezone)
    incident(system, plant, start + timedelta(hours=9), None)
    admin = client_for(system.member).get(plant_path(system, plant))
    viewer = client_for(viewer_of(system)).get(plant_path(system, plant))
    assert admin.status_code == viewer.status_code == 200
    assert admin.json() == viewer.json()
    body = admin.json()
    assert (
        keys(body)
        == ANSWER
        | FORECAST_BASIS
        | DISPLAY_UNITS
        | FORECAST_DAY
        | FORECAST_ROW
        | PRODUCTION_DAY
        | PRODUCTION_ROW
        | {
            "slot_at",
            "issued_at",
            "status",
            "starts_at",
            "ends_at",
        }
    )
    assert all(len(day["rows"]) <= 52 for day in body["forecast"] + body["production"])


def test_only_a_member_reads_the_days_of_a_plant_of_an_active_location_in_the_address(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    sibling_region = submit_region(
        Member(system.member),
        system.tenant.pk,
        name="Sibling",
        latitude=41,
        longitude=30,
    )
    sibling = create_plant(
        Member(system.member),
        system.tenant.pk,
        sibling_region.pk,
        PlantParameters(production_start=plant_today(), name="Sibling"),
        Values(10, 10),
    )
    other_member = User.objects.create(username="other-member")
    other_tenant = Tenant.objects.create(name="Other")
    Membership.objects.create(user=other_member, tenant=other_tenant, role=WorkspaceRole.ADMIN)
    foreign_region = submit_region(
        Member(other_member),
        other_tenant.pk,
        name="Foreign",
        latitude=41.1,
        longitude=31,
    )
    foreign = create_plant(
        Member(other_member),
        other_tenant.pk,
        foreign_region.pk,
        PlantParameters(production_start=plant_today(), name="Foreign"),
        Values(10, 10),
    )
    member = client_for(system.member)
    allowed = member.get(plant_path(system, plant))
    assert allowed.status_code == 200
    for path in (
        plant_path(system, sibling),
        plant_path(system, foreign),
        plant_path(system, plant).replace(
            f"regions/{system.region.pk}/", f"regions/{foreign_region.pk}/"
        ),
    ):
        response = member.get(path)
        assert response.status_code == 404
        assert response.json()["code"] == "not_found"
    outsider = client_for(other_member).get(plant_path(system, plant))
    assert outsider.status_code == 403
    assert outsider.json()["code"] == "membership_required"
    Region.objects.filter(pk=system.region.pk).update(deleted_at=NOW)
    trashed = member.get(plant_path(system, plant))
    assert trashed.status_code == 404
    assert trashed.json()["code"] == "not_found"


def test_a_session_whose_membership_or_account_ended_reads_no_days(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    viewer = viewer_of(system)
    former_member, suspended = client_for(viewer), client_for(system.member)
    before_removal = former_member.get(plant_path(system, plant))
    assert before_removal.status_code == 200
    before_suspension = suspended.get(plant_path(system, plant))
    assert before_suspension.status_code == 200
    Membership.objects.filter(user=viewer).delete()
    User.objects.filter(pk=system.member.pk).update(is_active=False)
    ended = former_member.get(plant_path(system, plant))
    assert ended.status_code == 403
    assert ended.json()["code"] == "membership_required"
    signed_out = suspended.get(plant_path(system, plant))
    assert signed_out.status_code == 401
    assert signed_out.json()["code"] == "not_authenticated"


def one_a_minute(scope: str) -> override_settings:
    rates = cast(dict[str, str], settings.REST_FRAMEWORK.get("DEFAULT_THROTTLE_RATES", {}))
    return override_settings(
        REST_FRAMEWORK={
            **settings.REST_FRAMEWORK,
            "DEFAULT_THROTTLE_RATES": {**rates, scope: "1/min"},
        }
    )


def test_the_days_read_has_a_budget_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    system, plant = make_plant(monkeypatch)
    client = client_for(system.member)
    forecast = {"date": TODAY.isoformat()}
    with one_a_minute("days"):
        first = client.get(plant_path(system, plant))
        assert first.status_code == 200
        refused = client.get(plant_path(system, plant))
        forecast_response = client.get(plant_path(system, plant, "forecast"), forecast)
        assert forecast_response.status_code == 200
    assert refused.status_code == 429
    assert refused.json()["code"] == "throttled"
    assert 0 < int(refused["Retry-After"]) <= 60


def test_an_exhausted_forecast_budget_leaves_the_days_read_answering(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    client = client_for(system.member)
    forecast = {"date": TODAY.isoformat()}
    with one_a_minute("forecast"):
        first = client.get(plant_path(system, plant, "forecast"), forecast)
        assert first.status_code == 200
        throttled = client.get(plant_path(system, plant, "forecast"), forecast)
        assert throttled.status_code == 429
        days = client.get(plant_path(system, plant))
        assert days.status_code == 200
        repeated = client.get(plant_path(system, plant))
        assert repeated.status_code == 200


def held_read(monkeypatch: pytest.MonkeyPatch, outcome: Exception | None) -> tuple[Event, Event]:
    entered, release = Event(), Event()

    def held(*scope: Any, **explanations: Any) -> object:
        if not entered.is_set():
            entered.set()
            released = release.wait(30)
            assert released
            if outcome is not None:
                raise outcome
        return plant_days(*scope, **explanations)

    monkeypatch.setattr("pyracast.plants.api.plant_days", held)
    return entered, release


def status_of(user: User, path: str) -> int:
    try:
        client = Client(raise_request_exception=False)
        client.force_login(user)
        return client.get(path).status_code
    finally:
        connection.close()


@pytest.mark.parametrize(
    ("outcome", "first_status"),
    [(None, 200), (RuntimeError("defect"), 500)],
    ids=["ended", "failed"],
)
def test_one_days_read_at_a_time_and_the_next_after_it_ended_or_failed(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    outcome: Exception | None,
    first_status: int,
) -> None:
    monkeypatch.setattr(security_logger, "handlers", [caplog.handler])
    monkeypatch.setattr(security_logger, "propagate", False)
    caplog.set_level(logging.INFO, logger="pyracast.security")
    system, plant = make_plant(monkeypatch)
    viewer = client_for(viewer_of(system))
    path = plant_path(system, plant)
    entered, release = held_read(monkeypatch, outcome)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(status_of, system.member, path)
        try:
            started = entered.wait(30)
            assert started
            caplog.clear()
            meanwhile = viewer.get(path)
            events = [record for record in caplog.records if record.name == "pyracast.security"]
        finally:
            release.set()
        status = first.result(timeout=60)
        assert status == first_status
    assert meanwhile.status_code == 429
    assert meanwhile.json()["code"] == "throttled"
    assert meanwhile["Retry-After"] == "5"
    assert events == []
    after = viewer.get(path)
    assert after.status_code == 200


def status_in(client: Client, path: str) -> int:
    try:
        return client.get(path).status_code
    finally:
        connection.close()


def test_a_second_read_of_the_same_session_waits_for_it_and_is_refused_as_busy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    system, plant = make_plant(monkeypatch)
    path = plant_path(system, plant)
    first_tab = client_for(system.member)
    second_tab = Client()
    second_tab.cookies = first_tab.cookies
    entered, release = held_read(monkeypatch, None)
    with ThreadPoolExecutor(max_workers=1) as executor:
        first = executor.submit(status_in, first_tab, path)
        try:
            started = entered.wait(30)
            assert started
            meanwhile = second_tab.get(path)
        finally:
            release.set()
        status = first.result(timeout=60)
        assert status == 200
    assert meanwhile.status_code == 429
    assert meanwhile.json()["code"] == "session_busy"
    assert meanwhile["Retry-After"] == "1"
    after = second_tab.get(path)
    assert after.status_code == 200


def test_the_days_scope_admits_120_reads_an_hour() -> None:
    rates = cast(dict[str, str], settings.REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"])
    assert rates["days"] == "120/hour"
    assert rates["forecast"] == "60/min"


def queries_of(client: Client, system: System, plant: Plant) -> int:
    with CaptureQueriesContext(connection) as queries:
        response = client.get(plant_path(system, plant))
    assert response.status_code == 200
    return len(queries)


def test_the_queries_do_not_grow_with_production_days_resolution_or_history(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    system, plant, client = read.system, read.plant, read.client
    offsets = range(-7, 3)
    for offset in offsets:
        read.issue(offset)
    add_method_history(read, offsets, range(1))
    response = read.read("days")
    assert all(day["issue"] is not None for day in response["forecast"])
    counts: dict[str, int] = {}
    for days, minutes in ((1, 60), (30, 60), (30, 30)):
        ProductionObservation.objects.all().delete()
        for offset in range(1, days + 1):
            metered(system, plant, TODAY - timedelta(days=offset), minutes=minutes)
        counts[f"{days} days at {minutes} min"] = queries_of(client, system, plant)
    add_method_history(read, offsets, range(1, 10))
    counts["ten times the history"] = queries_of(client, system, plant)
    assert len(set(counts.values())) == 1, counts


def queries_of_each_day_read_alone(client: Client, system: System, plant: Plant) -> int:
    count = 0
    for offset in range(-7, 3):
        with CaptureQueriesContext(connection) as queries:
            forecast_read(client, system, plant, TODAY + timedelta(days=offset))
        count += len(queries)
    for offset in range(1, 31):
        with CaptureQueriesContext(connection) as queries:
            native_production_day(client, system, plant, TODAY - timedelta(days=offset))
        count += len(queries)
    return count


@pytest.mark.parametrize("outage", [False, True])
def test_the_days_read_issues_no_more_queries_than_its_days_read_one_by_one(
    series_reads: SeriesReads, outage: bool
) -> None:
    system, plant = series_reads.system, series_reads.plant
    for offset in range(-7, 3):
        series_reads.issue(offset)
    for offset in range(1, 31):
        metered(system, plant, TODAY - timedelta(days=offset))
    if outage:
        series_reads.outage()
    client = series_reads.client
    days = queries_of(client, system, plant)
    one_by_one = queries_of_each_day_read_alone(client, system, plant)
    assert days <= one_by_one, (days, one_by_one)


def best_of_five_alternately(*reads: Callable[[], HttpResponseBase]) -> list[float]:
    durations: list[list[float]] = [[] for _ in reads]
    for _ in range(5):
        for read, measured in zip(reads, durations, strict=True):
            start = perf_counter()
            response = read()
            measured.append(perf_counter() - start)
            assert response.status_code == 200
    return [min(measured) for measured in durations]


@pytest.mark.parametrize(
    "copies",
    [1, 10],
    ids=["ordinary", "tenfold-history"],
)
def test_the_days_read_takes_at_most_25_single_day_forecast_reads(
    series_reads: SeriesReads, copies: int
) -> None:
    read = series_reads
    system, plant, client = read.system, read.plant, read.client
    offsets = range(-7, 3)
    for offset in offsets:
        read.issue(offset)
    add_method_history(read, offsets, range(copies))
    issues = Counter(plant.methodissue_set.values_list("target_date", flat=True))
    assert issues == {
        local_day(offset): 1 + copies * (3 if offset < 0 else 2) for offset in offsets
    }
    for offset in range(1, 31):
        metered(system, plant, TODAY - timedelta(days=offset))
    parameters = {"date": TODAY.isoformat(), "resolution_minutes": "60"}
    days, single = best_of_five_alternately(
        lambda: client.get(plant_path(system, plant)),
        lambda: client.get(plant_path(system, plant, "forecast"), parameters),
    )
    assert days <= 25 * single, (days, single)
    forecasts = by_date(series_reads.read("days")["forecast"])
    assert {day for day, forecast in forecasts.items() if forecast["issue"] is not None} == set(
        issues
    )
    today_forecast = forecast_read(client, system, plant, TODAY)
    assert today_forecast["issue"] is not None


def test_plant_days_reports_served_resolution_on_fallback_quarter_and_missing_days(
    series_reads: SeriesReads,
) -> None:
    read = series_reads
    zone = read.system.region.timezone

    damaged = read.issue(-1, frozen=True)
    assert damaged.payloads is not None
    bad_60 = deepcopy(damaged.payloads["60"])
    bad_60["intervals"] = "damaged"
    stored_again(damaged, payloads={"60": bad_60})

    fallback = read.issue(0)
    assert fallback.payloads is not None
    stored_again(fallback, payloads={"60": deepcopy(fallback.payloads["60"])})

    quarter_issue = read.issue(1)
    assert quarter_issue.payloads is not None
    hourly = deepcopy(quarter_issue.payloads["60"])
    start, end = local_day_bounds(local_day(1), zone)
    step = timedelta(minutes=15)
    quarter_payload = deepcopy(hourly)
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (start + index * step).isoformat(),
            "end": (start + (index + 1) * step).isoformat(),
            "mean_power_mw": 5.0,
            "energy_mwh": 1.25,
            "partial_energy_mwh": 1.25,
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for index in range((end - start) // step)
    ]
    stored_again(
        quarter_issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )

    days_15 = plant_days(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        resolution_minutes=15,
    )
    by_day_15 = {day.date: day for day in days_15.forecast}
    assert by_day_15[local_day(-1)].unavailable_reason == ErrorCode.CALCULATION_OUT_OF_RANGE
    assert by_day_15[local_day(-1)].resolution_minutes is None
    assert by_day_15[local_day(0)].resolution_minutes == 60
    assert len(by_day_15[local_day(0)].rows) == 24
    assert by_day_15[local_day(1)].resolution_minutes == 15
    assert len(by_day_15[local_day(1)].rows) == 96
    assert by_day_15[local_day(2)].issue is None
    assert by_day_15[local_day(2)].resolution_minutes is None

    days_60 = plant_days(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        resolution_minutes=60,
    )
    by_day_60 = {day.date: day for day in days_60.forecast}
    assert by_day_60[local_day(0)].resolution_minutes == 60
    assert by_day_60[local_day(1)].resolution_minutes == 60
    assert by_day_60[local_day(2)].resolution_minutes is None

    http_days = read.read("days")
    assert all("resolution_minutes" not in row for row in http_days["forecast"])


def test_plant_days_serves_plant_quarter_interval_with_fallback_and_schema_bound(
    series_reads: SeriesReads,
) -> None:
    import json
    from io import StringIO

    from django.core.management import call_command

    from pyracast.plants.operations import set_plant_forecast_interval

    read = series_reads
    zone = read.system.region.timezone

    # Fallback day without "15" key.
    fallback = read.issue(0)
    assert fallback.payloads is not None
    stored_again(fallback, payloads={"60": deepcopy(fallback.payloads["60"])})

    # Quarter day with "15" key.
    quarter_issue = read.issue(1)
    assert quarter_issue.payloads is not None
    hourly = deepcopy(quarter_issue.payloads["60"])
    start, end = local_day_bounds(local_day(1), zone)
    step = timedelta(minutes=15)
    quarter_payload = deepcopy(hourly)
    quarter_payload["start"] = start.isoformat()
    quarter_payload["end"] = end.isoformat()
    quarter_payload["resolution_minutes"] = 15
    quarter_payload["intervals"] = [
        {
            "start": (start + index * step).isoformat(),
            "end": (start + (index + 1) * step).isoformat(),
            "mean_power_mw": 4.0,
            "energy_mwh": 1.0,
            "partial_energy_mwh": 1.0,
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for index in range((end - start) // step)
    ]
    stored_again(
        quarter_issue,
        payloads={"15": quarter_payload, "60": hourly},
        outage_scenarios={"15": None, "60": None},
    )

    # Hourly plant serves 24 rows for both days over HTTP /days/.
    hourly_http = by_date(read.read("days")["forecast"])
    assert len(hourly_http[local_day(0)]["rows"]) == 24
    assert len(hourly_http[local_day(1)]["rows"]) == 24

    # Switch plant to 15 minutes: HTTP /days/ follows plant setting with "60" fallback.
    set_plant_forecast_interval(
        Member(read.system.member),
        read.system.tenant.pk,
        read.system.region.pk,
        read.plant.pk,
        15,
    )
    answer = read.read("days")
    assert set(answer["display_units"]) == DISPLAY_UNITS
    assert "hourly_step" in answer["display_units"]
    assert "hourly_decimals" in answer["display_units"]
    quarter_http = by_date(answer["forecast"])
    assert len(quarter_http[local_day(0)]["rows"]) == 24
    assert len(quarter_http[local_day(1)]["rows"]) == 96
    assert all("resolution_minutes" not in row for row in answer["forecast"])

    # Generated OpenAPI schema declares maxItems == 104 for both saved day row lists.
    output = StringIO()
    call_command("spectacular", format="openapi-json", stdout=output)
    schema = json.loads(output.getvalue())
    schemas = schema["components"]["schemas"]
    assert schemas["ForecastDayOutput"]["properties"]["rows"]["maxItems"] == 104
    assert schemas["SavedProductionDayOutput"]["properties"]["rows"]["maxItems"] == 104


@pytest.mark.parametrize(
    ("timezone_name", "dst_day", "expected_hours", "expected_quarters", "expected_offsets"),
    [
        ("Europe/Berlin", date(2026, 3, 29), 23, 92, ("UTC+1", "UTC+2")),
        ("Europe/Berlin", date(2026, 10, 25), 25, 100, ("UTC+2", "UTC+1")),
        ("Antarctica/Troll", date(2026, 10, 25), 26, 104, None),
    ],
)
def test_quarter_clock_change_days_agree_across_forecast_days_and_workbook(
    monkeypatch: pytest.MonkeyPatch,
    timezone_name: str,
    dst_day: date,
    expected_hours: int,
    expected_quarters: int,
    expected_offsets: tuple[str, str] | None,
) -> None:
    from io import BytesIO
    from zoneinfo import ZoneInfo

    from openpyxl import load_workbook

    from pyracast.notifications.models import DEFAULT_SEND_TIME, NotificationDelivery
    from pyracast.notifications.operations import configure_reminders
    from pyracast.notifications.preparation import compose
    from pyracast.notifications.presentation import present_report
    from pyracast.notifications.scheduler import enqueue_due
    from pyracast.notifications.send_window import regular_slot
    from pyracast.notifications.workbook import build_workbook
    from pyracast.plants.models import ForecastSeries, MethodIssue, MethodIssueOrigin
    from pyracast.plants.operations import set_plant_forecast_interval
    from tests.support.method_issues import capacity_of, enroll
    from tests.support.notifications import member_set

    system, plant = make_plant(monkeypatch)
    Region.objects.filter(pk=system.region.pk).update(
        timezone=timezone_name, approved_at=datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    )
    SiteBinding.objects.filter(pk=system.binding.pk).update(timezone=timezone_name)
    assert plant.current_configuration_id is not None
    PlantConfiguration.objects.filter(pk=plant.current_configuration_id).update(
        timezone=timezone_name
    )
    system.region.timezone = timezone_name
    system.binding.timezone = timezone_name
    plant.refresh_from_db()

    facts = enroll(system, plant, monkeypatch, at=datetime(2026, 1, 10, 9, 0, tzinfo=UTC))
    set_plant_forecast_interval(
        Member(system.member), system.tenant.pk, system.region.pk, plant.pk, 15
    )

    start, end = local_day_bounds(dst_day, timezone_name)
    step_15 = timedelta(minutes=15)
    step_60 = timedelta(hours=1)
    assert (end - start) // step_15 == expected_quarters
    assert (end - start) // step_60 == expected_hours

    quarter_intervals = [
        {
            "start": (start + idx * step_15).isoformat(),
            "end": (start + (idx + 1) * step_15).isoformat(),
            "mean_power_mw": round(1.0 + (idx % 4) * 0.2, 4),
            "energy_mwh": round(0.25 + (idx % 4) * 0.05, 4),
            "partial_energy_mwh": round(0.25 + (idx % 4) * 0.05, 4),
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for idx in range(expected_quarters)
    ]
    hourly_intervals = [
        {
            "start": (start + hour * step_60).isoformat(),
            "end": (start + (hour + 1) * step_60).isoformat(),
            "mean_power_mw": 1.3,
            "energy_mwh": 1.3,
            "partial_energy_mwh": 1.3,
            "coverage_fraction": 1.0,
            "complete": True,
        }
        for hour in range(expected_hours)
    ]
    total_energy = round(expected_hours * 1.3, 4)
    daylight = {
        "windows": [{"start": start.isoformat(), "end": end.isoformat()}],
        "complete": True,
        "energy_mwh": total_energy,
        "partial_energy_mwh": total_energy,
        "coverage_fraction": 1.0,
        "status": "normal",
        "sunrise": start.isoformat(),
        "sunset": end.isoformat(),
    }
    base_payload: dict[str, object] = {
        "start": start.isoformat(),
        "end": end.isoformat(),
        "complete": True,
        "energy_mwh": total_energy,
        "daylight": daylight,
        "provenance": {"series": ForecastSeries.OPEN_BLEND_V2.value},
        "limit_mw": 100.0,
        "factor": 1.0,
        "configuration": {},
        "model_version": ForecastSeries.OPEN_BLEND_V2.value,
        "quality_flags": [],
    }
    slot_at = start - timedelta(hours=3)
    MethodIssue.objects.create(
        plant_id=plant.pk,
        capacity=capacity_of(plant),
        facts=facts,
        configuration_id=plant.current_configuration_id,
        target_date=dst_day,
        slot_at=slot_at,
        reference_at=slot_at,
        issued_at=slot_at,
        cutoff_at=start + timedelta(hours=16),
        version=ForecastSeries.OPEN_BLEND_V2,
        mode="paid",
        status="issued",
        origin=MethodIssueOrigin.LIVE,
        payloads={
            "60": {**base_payload, "resolution_minutes": 60, "intervals": hourly_intervals},
            "15": {**base_payload, "resolution_minutes": 15, "intervals": quarter_intervals},
        },
        outage_scenarios={"60": None, "15": None},
        steps=[
            {"start": row["start"], "end": row["end"], "power_mw": row["mean_power_mw"]}
            for row in hourly_intervals
        ],
        inputs={
            "site": {
                "latitude": float(facts.latitude),
                "longitude": float(facts.longitude),
                "timezone": timezone_name,
            },
            "as_of": slot_at.isoformat(),
            "weather_ids": [],
            "meter_snapshot_ids": [],
        },
    )

    read_now = start + timedelta(hours=12)
    monkeypatch.setattr(timezone, "now", lambda: read_now)
    client = client_for(system.member)

    # 1. Real forecast reader (GET .../forecast/ omitting resolution_minutes)
    forecast_response = client.get(
        plant_path(system, plant, "forecast"),
        {"date": dst_day.isoformat()},
    )
    assert forecast_response.status_code == 200, forecast_response.content
    forecast_body = cast(dict[str, Any], forecast_response.json())
    result = cast(dict[str, Any], forecast_body["result"])
    assert result["resolution_minutes"] == 15
    forecast_rows = cast(list[dict[str, Any]], result["intervals"])
    assert len(forecast_rows) == expected_quarters
    assert datetime.fromisoformat(forecast_rows[0]["start"]) == start
    assert datetime.fromisoformat(forecast_rows[-1]["end"]) == end

    # 2. Real saved-day reader (GET .../days/)
    days_body = days_of(system, plant)
    saved_day = by_date(days_body["forecast"])[dst_day]
    saved_rows = cast(list[dict[str, Any]], saved_day["rows"])
    assert len(saved_rows) == expected_quarters
    assert [
        (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"])) for r in saved_rows
    ] == [
        (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
        for r in forecast_rows
    ]
    assert [r["mwh"] for r in saved_rows] == [r["energy_mwh"] for r in forecast_rows]

    zone = ZoneInfo(timezone_name)
    if expected_quarters == 92:
        local_hours = {datetime.fromisoformat(r["start"]).astimezone(zone).hour for r in saved_rows}
        assert 2 not in local_hours
    elif expected_quarters == 100:
        repeated = [
            datetime.fromisoformat(r["start"]).astimezone(zone)
            for r in saved_rows
            if datetime.fromisoformat(r["start"]).astimezone(zone).hour == 2
        ]
        assert len(repeated) == 8
        assert [stamp.utcoffset() for stamp in repeated[:4]] == [timedelta(hours=2)] * 4
        assert [stamp.utcoffset() for stamp in repeated[4:]] == [timedelta(hours=1)] * 4
    else:
        repeated_troll = [
            datetime.fromisoformat(r["start"]).astimezone(zone)
            for r in saved_rows
            if datetime.fromisoformat(r["start"]).astimezone(zone).hour in (1, 2)
        ]
        assert len(repeated_troll) == 16
        assert [stamp.utcoffset() for stamp in repeated_troll[:8]] == [timedelta(hours=2)] * 8
        assert [stamp.utcoffset() for stamp in repeated_troll[8:]] == [timedelta(0)] * 8

    # 3. Real morning-mail composition + workbook agreement for the Berlin clock-change cases
    if expected_offsets is not None:
        configure_reminders(
            Member(system.member),
            system.tenant.pk,
            system.region.pk,
            expected_member_set=member_set(system.tenant.pk),
            language="en",
            enabled=True,
            recipients=["admin@example.com"],
            now=slot_at,
        )
        mail_slot = regular_slot(dst_day, timezone_name, DEFAULT_SEND_TIME)
        delivery_ids = enqueue_due(mail_slot)
        delivery = NotificationDelivery.objects.get(pk=delivery_ids[0])
        prepared = compose(delivery, mail_slot)
        report = present_report(prepared.context, prepared_at=mail_slot, stale=False)
        report_day = next(day for day in report.days if day.day == dst_day)
        assert len(report_day.intervals) == expected_hours
        assert len(report_day.quarter_intervals) == expected_quarters
        assert [(row.start, row.end) for row in report_day.quarter_intervals] == [
            (datetime.fromisoformat(r["start"]), datetime.fromisoformat(r["end"]))
            for r in saved_rows
        ]
        wb = load_workbook(BytesIO(build_workbook(report)))
        sheet = wb.active
        assert sheet is not None
        a_col = [sheet.cell(r, 1).value for r in range(1, sheet.max_row + 1)]
        hourly_r = a_col.index("Hourly values") + 1
        quarter_r = a_col.index("15-minute values") + 1
        hourly_sheet_rows = [
            r
            for r in range(hourly_r + 1, quarter_r)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and isinstance(sheet.cell(r, 2).value, datetime)
        ]
        quarter_sheet_rows = [
            r
            for r in range(quarter_r + 1, sheet.max_row + 1)
            if isinstance(sheet.cell(r, 1).value, datetime)
            and isinstance(sheet.cell(r, 2).value, datetime)
        ]
        assert len(hourly_sheet_rows) == expected_hours
        assert len(quarter_sheet_rows) == expected_quarters
        formats = {sheet.cell(r, 1).number_format for r in quarter_sheet_rows}
        for offset in expected_offsets:
            assert f'hh:mm"\n{offset}"' in formats
        if expected_quarters == 100:
            two_am_formats = [
                sheet.cell(r, 1).number_format
                for r in quarter_sheet_rows
                if cast(datetime, sheet.cell(r, 1).value).hour == 2
            ]
            assert two_am_formats == ['hh:mm"\nUTC+2"'] * 4 + ['hh:mm"\nUTC+1"'] * 4


def test_linked_licensed_plant_tomorrow_keeps_post_1530_updates_on_forecast_and_saved_days(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import time
    from zoneinfo import ZoneInfo

    from pyracast.plants.models import LicenceKind, MeasurementBasis, RegimeOrigin, SellerKind
    from pyracast.plants.regime import InitialRegime, declare_initial_regime
    from tests.support.series_reads import official_mapping

    read = series_reads
    zone = ZoneInfo("Europe/Istanbul")
    declare_initial_regime(
        read.system.member,
        read.plant,
        read.system.region,
        InitialRegime(licence_kind=LicenceKind.LICENSED, seller=SellerKind.SELF),
        local_day(-10),
        origin=RegimeOrigin.WORKSPACE,
    )
    official_mapping(read, MeasurementBasis.NET_EXPORT)
    tomorrow = local_day(1)
    today = local_day(0)
    read.issue(1, issued_at=datetime.combine(today, time(9, 50), zone), power_mw=10.0)
    issue_1550 = read.issue(1, issued_at=datetime.combine(today, time(15, 50), zone), power_mw=15.0)
    issue_1750 = read.issue(1, issued_at=datetime.combine(today, time(17, 50), zone), power_mw=18.0)

    # At 16:00 Istanbul on D-1: tomorrow shows 15:50 (post-15:30) on both forecast/ and days/.
    at_1600 = datetime.combine(today, time(16, 0), zone).astimezone(UTC)
    monkeypatch.setattr(timezone, "now", lambda: at_1600)
    online_1600 = read.forecast(1)
    assert online_1600["selection"]["forecast_id"] == issue_1550.pk
    saved_1600 = {d["date"]: d for d in read.read("days")["forecast"]}[tomorrow.isoformat()]
    assert datetime.fromisoformat(saved_1600["issue"]["slot_at"]) == issue_1550.slot_at

    # At 18:00 Istanbul on D-1: tomorrow shows 17:50 on both forecast/ and days/.
    at_1800 = datetime.combine(today, time(18, 0), zone).astimezone(UTC)
    monkeypatch.setattr(timezone, "now", lambda: at_1800)
    online_1800 = read.forecast(1)
    assert online_1800["selection"]["forecast_id"] == issue_1750.pk
    saved_1800 = {d["date"]: d for d in read.read("days")["forecast"]}[tomorrow.isoformat()]
    assert datetime.fromisoformat(saved_1800["issue"]["slot_at"]) == issue_1750.slot_at
