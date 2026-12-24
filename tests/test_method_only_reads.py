import json
from datetime import date, datetime, time, timedelta
from itertools import product
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from django.contrib.auth.models import User
from django.test import Client

from pyracast.accounts.models import Membership, WorkspaceRole
from pyracast.forecasts.models import CollectionJob, CollectionJobStatus
from pyracast.local_time import local_day_bounds
from pyracast.plants.models import (
    CalibrationRun,
    ForecastSeries,
    Plant,
    ProductionObservation,
    PublishedSeries,
)
from tests.support.domain import NOW, ProviderSystem, System, with_provider_site
from tests.support.invariants import stored_again
from tests.support.performance_history import (
    ProviderReads,
    activated_calibration,
    estimated_actuals,
    with_provider_archive,
)
from tests.support.plant_operations import make_plant, publish_snapshot, snapshot_for
from tests.support.series_reads import SeriesReads, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)

FORECAST_KEYS = {
    "tenant_id",
    "workspace_name",
    "region_id",
    "plant_name",
    "forecast_basis",
    "assumed_state",
    "provisional_record_days",
    "production_by_upload",
    "old_production_day",
    "forecast_update",
    "forecast_reasons",
    "plant_id",
    "date",
    "timezone",
    "as_of",
    "configuration_id",
    "freshness",
    "stale_reason",
    "unavailable_reason",
    "result",
    "retrospective",
    "outage_scenario",
    "issue",
    "selection",
}
RESULT_KEYS = {
    "start",
    "end",
    "resolution_minutes",
    "limit_mw",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
    "quality_flags",
    "daylight",
    "intervals",
    "configuration",
}
DAYLIGHT_KEYS = {
    "status",
    "sunrise",
    "sunset",
    "windows",
    "duration_seconds",
    "coverage_seconds",
    "valid_coverage_seconds",
    "coverage_fraction",
    "input_coverage_seconds",
    "input_coverage_fraction",
    "complete",
    "energy_mwh",
    "partial_energy_mwh",
}
INTERVAL_KEYS = {
    "start",
    "end",
    "mean_power_mw",
    "energy_mwh",
    "partial_energy_mwh",
    "coverage_fraction",
    "complete",
    "quality_flags",
}
CONFIGURATION_KEYS = {
    "id",
    "revision",
    "dc_capacity_mw",
    "inverter_capacity_mw",
    "export_limit_mw",
    "measurement_basis",
}
SCENARIO_KEYS = {"evaluated_at", "status", "incident_revision_ids", "incidents", "result"}
PRIVATE_KEYS = {"provenance", "factor", "model_version", "version", "members", "series", "policy"}


def _comparison(read: SeriesReads, first: int, last: int) -> dict[str, Any]:
    return read.read(
        "performance", start_date=local_day(first).isoformat(), end_date=local_day(last).isoformat()
    )


def _forecast_answers(read: SeriesReads) -> dict[tuple[int, int], bytes]:
    answers = {}
    for offset, resolution in product(range(-3, 3), (15, 60)):
        response = read.client.get(
            read.path("forecast"),
            {"date": local_day(offset).isoformat(), "resolution_minutes": str(resolution)},
        )
        assert response.status_code == 200, response.content
        answers[offset, resolution] = response.content
    return answers


def _other_answers(read: SeriesReads) -> dict[str, bytes]:
    tenant = f"/api/tenants/{read.system.tenant.pk}"
    region = f"{tenant}/regions/{read.system.region.pk}"
    paths = {
        "days": read.path("days"),
        "default_comparison": read.path("performance"),
        "performance": (
            f"{read.path('performance')}?start_date={local_day(-90)}&end_date={local_day(-1)}"
        ),
        "sites": f"{tenant}/sites/",
        "reminders": f"{region}/reminders/",
    }
    answers = {}
    for name, path in paths.items():
        response = read.client.get(path)
        assert response.status_code == 200, response.content
        answers[name] = response.content
    return answers


def _seed_archives(read: ProviderReads) -> None:
    configuration = read.plant.current_configuration
    assert configuration is not None
    active = activated_calibration(
        read.system, configuration, 0.8, local_day(-30), NOW - timedelta(days=10)
    )
    CalibrationRun.objects.create(
        plant=read.plant,
        configuration=configuration,
        binding=read.system.binding,
        requested_by=read.system.member,
        window_start=local_day(-20),
        window_end=local_day(-14),
        cutoff_at=NOW,
        completed_at=NOW,
        status="ready",
        factor=0.9,
    )
    Plant.objects.filter(pk=read.plant.pk).update(
        automatic_calibration_enabled=True,
        automatic_calibration_enabled_by=active.requested_by,
        next_calibration_check_at=NOW + timedelta(days=1),
    )
    _store_legacy_forecasts(read.system, read.plant)
    for hour, status in enumerate((CollectionJobStatus.PENDING, CollectionJobStatus.FAILED), 1):
        scheduled = NOW + timedelta(hours=hour)
        CollectionJob.objects.create(
            binding=read.system.binding,
            scheduled_for=scheduled,
            available_at=scheduled,
            target_date=local_day(1),
            status=status,
        )


def _store_legacy_forecasts(system: ProviderSystem, plant: Plant) -> None:
    for offset in range(-3, 3):
        day = local_day(offset)
        start, _ = local_day_bounds(day, system.region.timezone)
        snapshot = publish_snapshot(
            snapshot_for(system, day, collected_at=min(NOW, start) - timedelta(hours=12))
        )
        issuance = plant.forecastissuance_set.get(snapshot=snapshot, target_date=day)
        for result in issuance.payloads.values():
            result["daylight"]["energy_mwh"] = 123.456
            result["energy_mwh"] = 123.456
        stored_again(issuance)
    publish_snapshot(estimated_actuals(system, local_day(-2), 0.25, NOW - timedelta(days=1)))


def _record_series(system: System, plant: Plant, series: ForecastSeries, at: datetime) -> None:
    PublishedSeries.objects.create(
        plant=plant,
        first_day=date(2025, 1, 1),
        recorded_at=at,
        series=series,
        actor=system.admin,
        reason="Select the published series",
    )


def _login_as(client: Client, system: System, role: WorkspaceRole) -> None:
    actor = system.member
    if role == WorkspaceRole.VIEWER:
        actor = User.objects.create_user("viewer")
        Membership.objects.create(user=actor, tenant=system.tenant, role=role)
    client.force_login(actor)


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_customer_answers_do_not_change_when_legacy_forecasts_are_stored(
    series_reads: SeriesReads, role: WorkspaceRole
) -> None:
    read = series_reads
    _record_series(
        read.system, read.plant, ForecastSeries.OPEN_BLEND_V2, NOW - timedelta(seconds=2)
    )
    zone = ZoneInfo(read.system.region.timezone)
    for offset in range(-3, 3):
        for hour in (8, 9):
            read.issue(
                offset,
                issued_at=datetime.combine(local_day(min(offset - 1, 0)), time(hour, 50), zone),
            )
    for offset in range(-3, 0):
        read.meter(offset, energy_mwh=0)
    read.outage()
    _login_as(read.client, read.system, role)
    before = _forecast_answers(read)
    other_before = _other_answers(read)
    assert all(json.loads(answer)["issue"] is not None for answer in before.values())
    assert json.loads(before[0, 60])["outage_scenario"] is not None
    default_comp = json.loads(other_before["default_comparison"])
    full_perf = json.loads(other_before["performance"])
    assert default_comp["compared_days"] == 0
    assert default_comp["days"][0]["reason"] == "full_outage"
    assert all(h["forecast_energy_mwh"] == 0.0 for h in default_comp["days"][0]["hours"])
    assert all(h["actual_energy_mwh"] is not None for h in default_comp["days"][0]["hours"])
    assert full_perf["compared_days"] == 0
    assert (
        sum(1 for day in full_perf["days"] if day["reason"] == "full_outage" and day["hours"]) == 3
    )

    _seed_archives(with_provider_archive(read))
    _record_series(read.system, read.plant, ForecastSeries.SOLCAST, NOW - timedelta(seconds=1))

    after = _forecast_answers(read)
    other_after = _other_answers(read)
    assert all(b"123.456" not in answer for answer in (*after.values(), *other_after.values()))
    assert after == before, {
        "other_reads": [name for name in other_before if other_before[name] != other_after[name]],
    }
    assert other_after == other_before


@pytest.mark.parametrize("role", [WorkspaceRole.ADMIN, WorkspaceRole.VIEWER])
def test_legacy_forecasts_alone_leave_customer_figures_empty(
    client: Client, monkeypatch: pytest.MonkeyPatch, role: WorkspaceRole
) -> None:
    system, plant = make_plant(monkeypatch)
    _store_legacy_forecasts(with_provider_site(system), plant)
    configuration_id = plant.current_configuration_id
    assert configuration_id is not None
    for offset in range(-3, 0):
        start, _ = local_day_bounds(local_day(offset), system.region.timezone)
        ProductionObservation.objects.bulk_create(
            ProductionObservation(
                plant=plant,
                configuration_id=configuration_id,
                measurement_basis="net_export",
                starts_at=start + timedelta(hours=hour),
                ends_at=start + timedelta(hours=hour + 1),
                energy_mwh=20,
                recorded_by=system.member,
                source="meter",
            )
            for hour in range(24)
        )
    _login_as(client, system, role)
    path = f"/api/tenants/{system.tenant.pk}/regions/{system.region.pk}/plants/{plant.pk}"

    def read(endpoint: str, **query: str | int) -> dict[str, Any]:
        response = client.get(f"{path}/{endpoint}/", query)
        assert response.status_code == 200, response.content
        assert b"123.456" not in response.content
        body: dict[str, Any] = response.json()
        return body

    for with_series in (False, True):
        if with_series:
            _record_series(system, plant, ForecastSeries.SOLCAST, NOW - timedelta(seconds=1))
        for offset, resolution in product(range(-3, 3), (15, 60)):
            day = read(
                "forecast", date=local_day(offset).isoformat(), resolution_minutes=resolution
            )
            assert day["freshness"] == "missing"
            assert day["result"] is day["issue"] is day["selection"] is None
            assert day["unavailable_reason"] == "forecast_unavailable"
        for day in read("days")["forecast"]:
            assert day["freshness"] == "missing"
            assert day["rows"] == []
        comparison = read(
            "performance", start_date=local_day(-3).isoformat(), end_date=local_day(-1).isoformat()
        )
        assert comparison["compared_days"] == 0
        assert [(day["compared_intervals"], day["reason"]) for day in comparison["days"]] == [
            (0, "forecast_not_available")
        ] * 3


def _legacy_forecast(read: ProviderReads) -> int:
    snapshot = read.snapshot(-1)
    issuance = read.plant.forecastissuance_set.get(snapshot=snapshot, target_date=local_day(-1))
    for result in issuance.payloads.values():
        result["daylight"]["energy_mwh"] = 123.456
        result["energy_mwh"] = 123.456
    stored_again(issuance)
    read.meter(-1)
    return snapshot.pk


@pytest.mark.parametrize("recorded", [False, True], ids=["no-series", "legacy-series"])
def test_a_saved_forecast_supplies_no_customer_figures(
    series_reads: SeriesReads, recorded: bool
) -> None:
    forecast_id = _legacy_forecast(with_provider_archive(series_reads))
    if recorded:
        _record_series(
            series_reads.system,
            series_reads.plant,
            ForecastSeries.SOLCAST,
            NOW - timedelta(seconds=1),
        )

    outlooks = [
        series_reads.forecast(-1, resolution, **choice)
        for resolution in (15, 60)
        for choice in ({}, {"selection_mode": "best"})
    ]
    selected = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(-1).isoformat(), "forecast_id": str(forecast_id)},
    )
    days = series_reads.read("days")["forecast"]
    comparison = _comparison(series_reads, -1, -1)

    for outlook in outlooks:
        assert outlook["freshness"] == "missing"
        assert outlook["result"] is outlook["issue"] is outlook["selection"] is None
    assert selected.status_code == 400, selected.content
    assert selected.json()["fields"]["forecast_id"] == "Choose one of this day's forecast times."
    assert all(day["total_mwh"] is None and day["rows"] == [] for day in days)
    assert comparison["compared_days"] == 0
    assert comparison["days"][0]["reason"] == "forecast_not_available"
    assert "123.456" not in str((outlooks, selected.content, days, comparison))


@pytest.mark.parametrize("endpoint", ["forecast", "days", "performance"])
def test_each_day_read_has_its_own_figure_states(series_reads: SeriesReads, endpoint: str) -> None:
    _legacy_forecast(with_provider_archive(series_reads))
    series_reads.issue(-3)
    series_reads.meter(-3)
    if endpoint == "forecast":
        series_reads.retrospective(-4, time(9, 50))
        for offset in (-4, -3, -2, -1):
            outlook = series_reads.forecast(offset)
            assert (
                outlook["result"] is not None,
                outlook["issue"] is not None,
                outlook["retrospective"] is not None,
            ) == (offset == -3, offset == -3, offset == -4), outlook["date"]
    else:
        if endpoint == "days":
            for day in series_reads.read("days")["forecast"]:
                if day["total_mwh"] is not None:
                    assert day["issue"] is not None, day["date"]
        else:
            for day in _comparison(series_reads, -3, -1)["days"]:
                if day["compared_intervals"] > 0:
                    assert day["forecast_slot_at"] is not None, day["date"]


def _assert_public_values(value: object) -> None:
    if isinstance(value, dict):
        assert PRIVATE_KEYS.isdisjoint(value)
        for child in value.values():
            _assert_public_values(child)
    elif isinstance(value, list):
        for child in value:
            _assert_public_values(child)
    elif isinstance(value, str):
        assert value not in ForecastSeries.values


def _assert_result_keys(result: dict[str, Any]) -> None:
    assert set(result) == RESULT_KEYS
    assert set(result["daylight"]) == DAYLIGHT_KEYS
    assert all(set(window) == {"start", "end"} for window in result["daylight"]["windows"])
    assert result["intervals"]
    assert all(set(row) == INTERVAL_KEYS for row in result["intervals"])
    assert set(result["configuration"]) == CONFIGURATION_KEYS


@pytest.mark.parametrize(("offset", "resolution"), list(product((-1, 0, 1), (15, 60))))
def test_forecast_projects_the_public_figure_and_outage(
    series_reads: SeriesReads, offset: int, resolution: int
) -> None:
    issue = series_reads.issue(offset, frozen=offset == -1)
    if offset == 0:
        series_reads.outage()

    outlook = series_reads.forecast(offset, resolution)

    assert outlook["result"] is not None
    assert datetime.fromisoformat(outlook["issue"]["issued_at"]) == issue.issued_at
    assert set(outlook) == FORECAST_KEYS
    assert outlook["tenant_id"] == series_reads.system.tenant.pk
    assert outlook["workspace_name"] == series_reads.system.tenant.name
    assert outlook["region_id"] == series_reads.plant.region_id
    assert outlook["plant_name"] == series_reads.plant.name
    assert outlook["forecast_basis"]["panel_capacity_mwp"] == 92
    assert outlook["assumed_state"] is None
    assert outlook["forecast_reasons"] == []
    assert outlook["retrospective"] is None
    assert set(outlook["issue"]) == {"slot_at", "issued_at"}
    _assert_result_keys(outlook["result"])
    scenario = outlook["outage_scenario"]
    if offset in (-1, 1):
        assert scenario is None
    else:
        assert set(scenario) == SCENARIO_KEYS
        _assert_result_keys(scenario["result"])
        assert {row["mean_power_mw"] for row in scenario["result"]["intervals"]} == {0}
    if offset == -1:
        as_issued = series_reads.read(
            "forecast",
            date=local_day(offset).isoformat(),
            resolution_minutes=str(resolution),
            as_issued="true",
        )
        frozen_scenario = as_issued["outage_scenario"]
        assert set(frozen_scenario) == SCENARIO_KEYS
        _assert_result_keys(frozen_scenario["result"])
        assert {row["mean_power_mw"] for row in frozen_scenario["result"]["intervals"]} == {35}
    _assert_public_values(outlook)


@pytest.mark.parametrize(("offset", "status"), [(-367, 400), (-366, 200), (2, 200), (3, 400)])
def test_forecast_date_window(series_reads: SeriesReads, offset: int, status: int) -> None:
    response = series_reads.client.get(
        series_reads.path("forecast"), {"date": local_day(offset).isoformat()}
    )

    assert response.status_code == status, response.content
    if status == 400:
        assert response.json()["code"] == "date_out_of_range"


def test_days_read_has_seven_past_days_and_two_future_days(series_reads: SeriesReads) -> None:
    dates = [day["date"] for day in series_reads.read("days")["forecast"]]

    assert dates == [local_day(offset).isoformat() for offset in range(-7, 3)]
