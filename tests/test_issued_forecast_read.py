from copy import deepcopy
from datetime import datetime, timedelta
from typing import Any

import pytest
from django.db import connection, transaction
from django.utils import timezone
from psycopg import sql

from pyracast.plants.capacity import Row
from pyracast.plants.models import MethodIssue, Plant
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("resolution", [30, 60])
def test_forecast_uses_the_published_issue_at_each_resolution(
    series_reads: SeriesReads, resolution: int
) -> None:
    series_reads.snapshot(1)
    issue = series_reads.issue(1)

    answer = series_reads.forecast(1, resolution)
    assert answer["issue"] == {
        "issued_at": "2026-11-09T12:00:00Z",
        "slot_at": "2026-11-09T12:00:00Z",
    }
    assert issue.payloads is not None
    payload = public_result(issue.payloads[str(resolution)])
    assert answer["result"] == payload
    assert answer["result"]["energy_mwh"] == 24 * 76
    assert len(answer["result"]["intervals"]) == 1440 // resolution
    assert not {"inputs", "diagnostics", "steps", "mode", "facts"} & keys(
        {key: value for key, value in answer.items() if key != "selection"}
    )
    assert answer["selection"] == {
        "mode": "auto",
        "rule": "latest",
        "forecast_id": issue.pk,
        "options": [
            {
                "forecast_id": issue.pk,
                "fetched_at": answer["issue"]["issued_at"],
                "slot_at": answer["issue"]["slot_at"],
            }
        ],
    }


def public_result(stored: dict[str, Any]) -> dict[str, Any]:
    expected = deepcopy(stored)
    for key in ("factor", "model_version", "provenance"):
        del expected[key]
    del expected["daylight"]["policy"]
    del expected["daylight"]["energy_scope"]
    expected["daylight"].setdefault("input_coverage_seconds", None)
    expected["daylight"].setdefault("input_coverage_fraction", None)
    for interval in expected["intervals"]:
        interval.setdefault("quality_flags", [])
    return expected


def keys(value: Any) -> set[str]:
    if isinstance(value, dict):
        return set(value).union(*(keys(child) for child in value.values()))
    if isinstance(value, list):
        return set().union(*(keys(child) for child in value))
    return set()


@pytest.mark.parametrize("effect", ["plant_stopped", "unknown"])
def test_an_open_outage_updates_the_shown_issue(series_reads: SeriesReads, effect: str) -> None:
    rows = (Row(1, HISTORY_FROM, 100, 92), Row(2, local_day(1), 76, 92))
    enrol_capacity(series_reads.plant, series_reads.system.admin, NOW - timedelta(days=5), rows)
    series_reads.issue(1)
    series_reads.outage(effect)

    outlook = series_reads.forecast(1)
    assert outlook.get("issue") is not None
    scenario = outlook["outage_scenario"]
    if effect == "unknown":
        assert scenario["status"] == "unknown_impact"
        assert scenario["result"]["energy_mwh"] is None
    else:
        assert scenario["status"] == "estimated"
        assert {row["mean_power_mw"] for row in scenario["result"]["intervals"]} == {0}


def test_an_open_outage_uses_the_issued_figures_without_private_metadata(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(1)
    series_reads.outage()
    assert issue.payloads is not None
    for key in ("provenance", "factor", "model_version"):
        del issue.payloads["60"][key]
    stored_again(issue)

    forecast = series_reads.forecast(1)

    assert forecast["result"]["energy_mwh"] == 76 * 24
    assert forecast["outage_scenario"]["result"]["energy_mwh"] == 0


def test_an_issue_without_optional_bounds_or_daylight_keeps_its_full_day_figures(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(-1)
    assert issue.payloads is not None
    for key in ("start", "end", "daylight"):
        del issue.payloads["60"][key]
    stored_again(issue)

    result = series_reads.forecast(-1)["result"]

    assert result["energy_mwh"] == 76 * 24
    assert "daylight" not in result
    assert result.keys().isdisjoint({"start", "end"})


def test_a_daylight_summary_without_windows_keeps_its_energy(series_reads: SeriesReads) -> None:
    issue = series_reads.issue(1)
    assert issue.payloads is not None
    daylight = issue.payloads["60"]["daylight"]
    del daylight["windows"]
    stored_again(issue)

    forecast = series_reads.forecast(1)["result"]["daylight"]
    assert "windows" not in forecast
    assert forecast["energy_mwh"] == daylight["energy_mwh"]
    day = days_by_date(series_reads)[local_day(1).isoformat()]
    assert day["daylight_windows"] is None
    assert day["total_mwh"] == forecast["energy_mwh"]


def test_past_forecast_keeps_its_saved_scenario_and_today_uses_the_open_outage(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(-1, frozen=True)
    series_reads.issue(0)
    series_reads.outage()

    past = series_reads.forecast(-1)
    assert past.get("issue") is not None
    assert past["freshness"] == "archived"
    assert datetime.fromisoformat(past["as_of"]) == issue.cutoff_at
    assert "archived_forecast" in past["result"]["quality_flags"]
    assert issue.outage_scenarios is not None
    frozen = deepcopy(issue.outage_scenarios["60"])
    frozen["result"] = public_result(frozen["result"])
    assert past["outage_scenario"] == frozen
    today = series_reads.forecast(0)
    assert datetime.fromisoformat(today["issue"]["issued_at"]).date() == local_day(-1)
    assert today["outage_scenario"]["result"]["energy_mwh"] == 0


def test_issue_becomes_stale_strictly_after_one_day_and_fifteen_minutes(
    series_reads: SeriesReads, monkeypatch: pytest.MonkeyPatch
) -> None:
    series_reads.issue(1, issued_at=NOW - timedelta(days=1, minutes=15))

    fresh = series_reads.forecast(1)
    assert fresh["freshness"] == "fresh"
    assert fresh["stale_reason"] is None
    monkeypatch.setattr(timezone, "now", lambda: NOW + timedelta(seconds=1))
    stale = series_reads.forecast(1)
    assert stale["freshness"] == "stale"
    assert stale["stale_reason"] == "collection_overdue"


@pytest.mark.parametrize("mode", ["auto", "best"])
def test_days_beyond_the_issue_horizon_are_refused(series_reads: SeriesReads, mode: str) -> None:
    series_reads.snapshot(3)
    response = series_reads.client.get(
        series_reads.path("forecast"), {"date": local_day(3).isoformat(), "selection_mode": mode}
    )
    assert response.status_code == 400
    assert response.json()["code"] == "date_out_of_range"


def test_an_issue_retains_the_configuration_it_was_published_with(
    series_reads: SeriesReads,
) -> None:
    from pyracast.plants.models import PlantConfiguration

    issue = series_reads.issue(1)
    published = issue.configuration
    assert published is not None
    replacement = PlantConfiguration.objects.create(
        plant=published.plant,
        region=published.region,
        binding=published.binding,
        revision=published.revision + 1,
        region_revision=published.region_revision,
        latitude=published.latitude,
        longitude=published.longitude,
        timezone=published.timezone,
        production_start=published.production_start,
        measurement_basis=published.measurement_basis,
        code_run=published.code_run,
        eic=published.eic,
        created_by=published.created_by,
    )
    Plant.objects.filter(pk=series_reads.plant.pk).update(current_configuration=replacement)

    answer = series_reads.forecast(1)
    assert answer["configuration_id"] == issue.configuration_id
    assert "previous_configuration" in answer["result"]["quality_flags"]


def _store_overflowing_energy(issue: MethodIssue) -> None:
    table = sql.Identifier(MethodIssue._meta.db_table)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            sql.SQL(
                "CREATE TEMP TABLE damaged ON COMMIT DROP AS SELECT * FROM {} WHERE id = %s"
            ).format(table),
            [issue.pk],
        )
        cursor.execute(
            "UPDATE damaged SET payloads = jsonb_set(payloads, %s, %s::jsonb)",
            [["60", "intervals", "0", "energy_mwh"], "1e400"],
        )
        cursor.execute(sql.SQL("DELETE FROM {} WHERE id = %s").format(table), [issue.pk])
        cursor.execute(sql.SQL("INSERT INTO {} SELECT * FROM damaged").format(table))


@pytest.mark.parametrize(
    ("damage", "fault"),
    [
        ("steps", "TypeError"),
        ("step", "ValueError"),
        ("power", "OverflowError"),
        ("negative_power", "ValueError"),
        ("missing_power", "ValueError"),
        ("reversed_steps", "ValueError"),
        ("overlapping_steps", "ValueError"),
        ("utc_overflow", "OverflowError"),
        ("naive_step", "ValueError"),
        ("missing:limit_mw", "KeyError"),
        ("invalid:limit_mw", "TypeError"),
        ("zero_limit", "ValueError"),
        ("missing:configuration", "KeyError"),
        ("invalid:configuration", "TypeError"),
        ("frozen_scenario", "ValueError"),
        ("flags_not_a_list", "TypeError"),
        ("object_flag", "TypeError"),
        ("interval_flag", "TypeError"),
        ("frozen_flag", "TypeError"),
        ("intervals_not_a_list", "TypeError"),
        ("interval_not_an_object", "TypeError"),
        ("daylight_not_an_object", "TypeError"),
        ("naive_interval", "ValueError"),
        ("non_text_interval", "TypeError"),
        ("text_figure", "TypeError"),
        ("boolean_figure", "TypeError"),
        ("overflowing_figure", "OverflowError"),
        ("scenario_not_an_object", "TypeError"),
        ("nested_result_field", "TypeError"),
        ("nested_daylight_field", "TypeError"),
        ("nested_window_field", "TypeError"),
        ("nested_interval_field", "TypeError"),
        ("nested_configuration_field", "TypeError"),
        ("nested_incident_field", "TypeError"),
        ("nested_incident_end", "TypeError"),
        ("nested_incident_cancellation", "TypeError"),
        ("nested_incident_figure", "TypeError"),
        ("nested_revision_id", "TypeError"),
        ("naive_window_start", "ValueError"),
        ("unreadable_window_end", "ValueError"),
        ("window_without_end", "KeyError"),
        ("reversed_window", "ValueError"),
        ("windows_not_array", "TypeError"),
        ("window_not_object", "TypeError"),
        ("frozen_window", "ValueError"),
    ],
)
def test_a_damaged_method_record_is_refused_without_exposing_its_body(
    series_reads: SeriesReads, damage: str, fault: str, caplog: pytest.LogCaptureFixture
) -> None:
    frozen = damage in {
        "frozen_scenario",
        "frozen_flag",
        "scenario_not_an_object",
        "nested_incident_field",
        "nested_incident_end",
        "nested_incident_cancellation",
        "nested_incident_figure",
        "nested_revision_id",
        "frozen_window",
    }
    damaged_window = "window" in damage
    offset = -1 if frozen else 1
    resolution = (
        "30"
        if damage
        in {
            "invalid:configuration",
            "daylight_not_an_object",
            "nested_result_field",
            "nested_daylight_field",
        }
        else "60"
    )
    issue = series_reads.issue(offset, frozen=frozen)
    assert issue.payloads is not None
    assert issue.steps is not None
    result = issue.payloads[resolution]
    result["private_test_value"] = "stored-forecast-body"
    steps = issue.steps
    private = {"version": "open-blend-v2"}
    operation, _, field = damage.partition(":")
    match operation:
        case "steps":
            issue.steps = []
        case "step":
            steps[0]["end"] = steps[0]["start"]
        case "power":
            steps[0]["power_mw"] = 10**400
        case "negative_power":
            steps[0]["power_mw"] = -1
        case "missing_power":
            steps[0]["power_mw"] = None
        case "reversed_steps":
            steps[0], steps[1] = steps[1], steps[0]
        case "overlapping_steps":
            steps[0]["end"] = steps[1]["end"]
        case "utc_overflow":
            steps[0]["start"] = "0001-01-01T00:00:00+23:59"
        case "naive_step":
            steps[0]["start"] = (
                datetime.fromisoformat(steps[0]["start"]).replace(tzinfo=None).isoformat()
            )
        case "missing":
            del result[field]
        case "invalid":
            result[field] = []
        case "zero_limit":
            result["limit_mw"] = 0
        case "frozen_scenario":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution]["status"] = "broken"
        case "flags_not_a_list":
            result["quality_flags"] = private
        case "object_flag":
            result["quality_flags"] = [private]
        case "interval_flag":
            result["intervals"][0]["quality_flags"] = [private]
        case "frozen_flag":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution]["result"]["quality_flags"] = [private]
        case "intervals_not_a_list":
            result["intervals"] = private
        case "interval_not_an_object":
            result["intervals"][0] = "broken"
        case "daylight_not_an_object":
            result["daylight"] = []
        case "naive_interval":
            result["intervals"][0]["start"] = "2026-11-10T00:00:00"
        case "non_text_interval":
            result["intervals"][0]["start"] = 0
        case "text_figure":
            result["partial_energy_mwh"] = "12"
        case "boolean_figure":
            result["intervals"][0]["energy_mwh"] = True
        case "scenario_not_an_object":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution] = []
        case "nested_result_field":
            result["complete"] = private
        case "nested_daylight_field":
            result["daylight"]["status"] = private
        case "nested_window_field":
            result["daylight"]["windows"][0]["start"] = private
        case "nested_interval_field":
            result["intervals"][0]["complete"] = private
        case "nested_configuration_field":
            result["configuration"]["measurement_basis"] = private
        case "nested_incident_field":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution]["incidents"] = [{"title": private}]
        case "nested_incident_end" | "nested_incident_cancellation" | "nested_incident_figure":
            assert issue.outage_scenarios is not None
            damaged_incident = {
                "nested_incident_end": {"ends_at": private},
                "nested_incident_cancellation": {"cancelled_at": 5},
                "nested_incident_figure": {"available_dc_mw": "12"},
            }[damage]
            issue.outage_scenarios[resolution]["incidents"] = [damaged_incident]
        case "nested_revision_id":
            assert issue.outage_scenarios is not None
            issue.outage_scenarios[resolution]["incident_revision_ids"] = [private]
        case "naive_window_start":
            result["daylight"]["windows"][0]["start"] = "2026-11-10T07:00:00"
        case "unreadable_window_end":
            result["daylight"]["windows"][0]["end"] = "sunset"
        case "window_without_end":
            del result["daylight"]["windows"][0]["end"]
        case "reversed_window":
            window = result["daylight"]["windows"][0]
            window["start"], window["end"] = window["end"], window["start"]
        case "windows_not_array":
            result["daylight"]["windows"] = None
        case "window_not_object":
            result["daylight"]["windows"][0] = []
        case "frozen_window":
            assert issue.outage_scenarios is not None
            window = issue.outage_scenarios[resolution]["result"]["daylight"]["windows"][0]
            window["end"] = window["start"]
    if not frozen:
        series_reads.outage()
    if damage == "overflowing_figure":
        _store_overflowing_energy(issue)
    else:
        stored_again(issue)

    series_reads.client.raise_request_exception = False
    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(offset).isoformat(), "resolution_minutes": resolution},
    )
    assert b"open-blend-v2" not in response.content
    assert response.status_code == 400
    assert response.json()["code"] == "calculation_out_of_range"
    assert set(response.json()) == {"code", "message"}
    assert b"stored-forecast-body" not in response.content
    assert "stored-forecast-body" not in caplog.text
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [
        f"method_issue:{issue.pk} error={fault}",
    ]
    if damage == "object_flag":
        series_reads.issue(2)
        days = {day["date"]: day for day in series_reads.read("days")["forecast"]}
        assert days[local_day(1).isoformat()]["unavailable_reason"] == "calculation_out_of_range"
        assert days[local_day(1).isoformat()]["rows"] == []
        assert days[local_day(2).isoformat()]["issue"] is not None
    if damaged_window:
        caplog.clear()
        day = days_by_date(series_reads)[local_day(offset).isoformat()]
        assert day["unavailable_reason"] == "calculation_out_of_range"
        assert day["rows"] == []
        assert day["issue"] is None
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error={fault}"]
    if frozen:
        series_reads.meter(-2)
        series_reads.meter(-1)
        series_reads.issue(-2)
        comparison = series_reads.read(
            "performance",
            start_date=local_day(-2).isoformat(),
            end_date=local_day(-1).isoformat(),
        )
        neighbour, damaged = comparison["days"]
        assert comparison["matched_days"] == 1
        assert neighbour["status"] == "matched"
        assert damaged["reason"] == "invalid_forecast_data"
        assert damaged["predicted_energy_mwh"] is None


def test_the_forecast_refuses_a_damaged_outage_overlapping_today(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    series_reads.issue(0)
    revision = series_reads.outage().revisions.get()
    assert series_reads.forecast(0)["outage_scenario"] is not None
    snapshot = dict(revision.snapshot)
    del snapshot["starts_at"]
    stored_again(revision, snapshot=snapshot)

    response = series_reads.client.get(
        series_reads.path("forecast"), {"date": local_day(0).isoformat()}
    )

    assert response.status_code == 400
    assert set(response.json()) == {"code", "message"}
    assert response.json()["code"] == "calculation_out_of_range"
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [f"incident_revision:{revision.pk} error=KeyError"]


def test_an_older_forecast_has_no_assumed_state(series_reads: SeriesReads) -> None:
    series_reads.issue(1)
    assert series_reads.forecast(1)["assumed_state"] is None
