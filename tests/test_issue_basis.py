import logging
from datetime import time, timedelta
from zoneinfo import ZoneInfo

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from pyracast.forecast_method.levels import METER_LAG_DAYS
from pyracast.method_forecasts.inputs import meter_window, recorded_call
from pyracast.method_forecasts.issue_basis import ForecastBasis, _safe_basis_with_rows
from pyracast.plants.models import MeasurementBasis, MethodIssue
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import enrol_capacity
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


def safe_forecast_basis(issue: MethodIssue) -> ForecastBasis | None:
    resolved = _safe_basis_with_rows(issue)
    return None if resolved is None else resolved[0]


def test_forecast_basis_uses_the_issue_window_after_corrections(series_reads: SeriesReads) -> None:
    read = series_reads
    issued = read.issue(1)
    partial = read.issue(2, partial=True)
    historical = read.retrospective(-3, time(8, 50))
    stored_again(
        historical, diagnostics={"configuration_assumed": True, "method": {"meter_days": 23}}
    )
    missing = read.forecast(-2)
    assert missing["forecast_basis"] is None
    for offset, row in [(1, issued), (2, partial), (-3, historical)]:
        answer = read.forecast(offset)
        if offset < 0:
            assert answer["forecast_basis"] is None
            answer = answer["retrospective"]
            assert "assumed_state" in answer
        call = recorded_call(row)
        assert (call.meter_known_by is not None) == (offset < 0)
        window = meter_window(call.site, call.meter_known_by)
        zone = ZoneInfo(call.site.plant.timezone)
        through = min(
            row.target_date - timedelta(days=METER_LAG_DAYS),
            (window.end - timedelta(seconds=1)).astimezone(zone).date(),
        )
        assert answer["forecast_basis"] == {
            "panel_capacity_mwp": 92,
            "limit_mw": 76,
            "limit_kind": "export_limit",
            "measurement_basis": "net_export",
            "simulated": offset < 0,
            "configuration_assumed": True if offset < 0 else None,
            "history_from": window.start.astimezone(zone).date().isoformat(),
            "history_through": through.isoformat(),
            "meter_days": 23 if offset < 0 else None,
            "latest_usable_production_day": None,
        }
    before = read.forecast(1)["forecast_basis"]
    enrol_capacity(read.plant, read.system.admin, NOW)
    read.meter(-2)
    after = read.forecast(1)
    assert after["forecast_basis"] == before
    with CaptureQueriesContext(connection) as queries:
        days = days_by_date(read)
    assert len(queries) <= 39
    assert days[local_day(1).isoformat()]["forecast_basis"] == before


def test_forecast_basis_omits_absent_history_and_isolates_bad_evidence(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    row = series_reads.issue(1)
    stored_again(row, inputs={}, diagnostics={})
    basis = series_reads.forecast(1)["forecast_basis"]
    assert basis["history_from"] is basis["history_through"] is basis["meter_days"] is None
    assert basis["panel_capacity_mwp"] == 92
    assert "forecast_read_fault" not in caplog.text
    assert row.payloads
    row.payloads["60"]["configuration"]["dc_capacity_mw"] = 0
    stored_again(row)
    result = series_reads.forecast(1)
    assert result["result"]
    assert result["forecast_basis"] is None
    assert "forecast_basis" in caplog.text


@pytest.mark.parametrize(
    ("capacity", "meter", "limit_kind"),
    [
        pytest.param(89.5, "net_export", "export_limit", id="panel-capacity"),
        pytest.param(92, "ac_generation", "inverter_capacity", id="meter-point"),
    ],
)
def test_forecast_basis_reports_the_recorded_configuration(
    series_reads: SeriesReads,
    caplog: pytest.LogCaptureFixture,
    capacity: float,
    meter: str,
    limit_kind: str,
) -> None:
    issue = series_reads.issue(1)
    assert issue.payloads
    hour = issue.payloads["60"]
    hour["configuration"] = {
        **hour["configuration"],
        "dc_capacity_mw": capacity,
        "measurement_basis": meter,
    }
    stored_again(issue)

    result = series_reads.forecast(1)
    assert result["result"]
    basis = result["forecast_basis"]
    assert basis is not None
    assert basis["panel_capacity_mwp"] == capacity
    assert basis["measurement_basis"] == meter
    assert basis["limit_kind"] == limit_kind
    assert "forecast_read_fault" not in caplog.text


def test_forecast_basis_uses_the_linked_rows_for_missing_fields(series_reads: SeriesReads) -> None:
    issue = series_reads.issue(1)
    assert issue.payloads
    issue.payloads["60"]["configuration"] = {}
    basis = safe_forecast_basis(issue)
    assert basis
    assert basis.panel_capacity_mwp == 92
    assert basis.measurement_basis == MeasurementBasis.NET_EXPORT


@pytest.mark.parametrize(
    "hour",
    [
        pytest.param([], id="hour"),
        pytest.param({"configuration": []}, id="configuration"),
        pytest.param({"configuration": {"dc_capacity_mw": None}}, id="null"),
        pytest.param({"configuration": {"dc_capacity_mw": True}}, id="boolean"),
        pytest.param({"configuration": {"dc_capacity_mw": "92"}}, id="text"),
        pytest.param({"configuration": {"dc_capacity_mw": float("inf")}}, id="infinite"),
        pytest.param({"configuration": {"dc_capacity_mw": 0}}, id="zero"),
        pytest.param({"configuration": {"dc_capacity_mw": -1}}, id="negative"),
        pytest.param({"configuration": {"measurement_basis": "unknown"}}, id="meter"),
    ],
)
def test_damaged_hourly_evidence_omits_the_basis_and_warns_once(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture, hour: object
) -> None:
    issue = series_reads.issue(1)
    issue.payloads = {"60": hour}
    assert safe_forecast_basis(issue) is None
    [fault] = [record for record in caplog.records if "forecast_read_fault" in record.message]
    assert fault.levelno == logging.WARNING
    assert f"step=forecast_basis record=method_issue:{issue.pk} " in fault.message


def test_forecast_basis_rejects_another_plants_facts(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    issue = series_reads.issue(1)
    issue.facts.plant_id += 1
    assert safe_forecast_basis(issue) is None
    assert caplog.text.count("forecast_read_fault") == 1
    assert "step=forecast_basis" in caplog.text


def test_only_consistent_evidence_describes_the_selected_issue(series_reads: SeriesReads) -> None:
    issue = series_reads.issue(1)
    assert issue.configuration
    assert issue.payloads
    hour = issue.payloads["60"]
    hour["limit_mw"] = None
    basis = safe_forecast_basis(issue)
    assert basis
    assert basis.limit_kind is None
    assert basis.limit_mw is None
    hour["limit_mw"] = 0
    basis = safe_forecast_basis(issue)
    assert basis is None
    hour["limit_mw"] = 85
    hour["configuration"]["measurement_basis"] = "unknown"
    basis = safe_forecast_basis(issue)
    assert basis is None
    hour["configuration"]["measurement_basis"] = MeasurementBasis.AC_GENERATION
    issue.configuration.measurement_basis = MeasurementBasis.AC_GENERATION
    basis = safe_forecast_basis(issue)
    assert basis
    assert basis.limit_kind == "inverter_capacity"
    assert basis.limit_mw == 85
    issue.inputs["site"]["timezone"] = "UTC"
    basis = safe_forecast_basis(issue)
    assert basis is None
    issue.inputs["site"]["timezone"] = issue.configuration.timezone
    issue.facts.history_from = issue.target_date
    basis = safe_forecast_basis(issue)
    assert basis
    assert basis.history_from == issue.target_date
    assert basis.history_through is None
    issue.facts.history_from += timedelta(days=1)
    basis = safe_forecast_basis(issue)
    assert basis is None
    issue.payloads = {}
    basis = safe_forecast_basis(issue)
    assert basis is None
    issue.configuration = None
    basis = safe_forecast_basis(issue)
    assert basis is None
# Run once beside this change.
