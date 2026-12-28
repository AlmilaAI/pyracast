from datetime import datetime, time
from itertools import product
from typing import Any

import pytest

from pyracast.shared_correction.centre_version import CENTRE_VERSIONS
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
    "has_confirmed_file",
    "old_production_day",
    "forecasts_off_since",
    "last_mail",
    "readings_unavailable",
    "forecast_update",
    "refresh_state",
    "forecast_reasons",
    "plant_id",
    "date",
    "figure_stamp",
    "timezone",
    "as_of",
    "configuration_id",
    "freshness",
    "stale_reason",
    "unavailable_reason",
    "result",
    "retrospective",
    "other_figure",
    "return_hours_available",
    "day_outages",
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


@pytest.mark.parametrize("endpoint", ["forecast", "days", "performance"])
def test_each_day_read_has_its_own_figure_states(series_reads: SeriesReads, endpoint: str) -> None:
    series_reads.meter(-1)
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
        assert value not in CENTRE_VERSIONS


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
    assert set(outlook["issue"]) == {"slot_at", "issued_at", "weather_arrived_at"}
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
