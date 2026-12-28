from copy import deepcopy
from datetime import date, datetime, timedelta
from typing import Any

import pytest
from django.contrib.auth.models import User
from django.db import connection, transaction
from django.utils import timezone
from psycopg import sql

from pyracast.accounts.models import Membership, Tenant, WorkspaceRole
from pyracast.local_time import local_day_bounds
from pyracast.plants.capacity import Row
from pyracast.plants.models import MethodIssue, Plant
from tests.support.domain import NOW
from tests.support.invariants import stored_again
from tests.support.method_issues import HISTORY_FROM, enrol_capacity
from tests.support.series_reads import SeriesReads, days_by_date, local_day
from tests.support.series_reads import series_reads_fixture as series_reads_fixture

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.mark.parametrize("resolution", [15, 60])
def test_forecast_uses_the_published_issue_at_each_resolution(
    series_reads: SeriesReads, resolution: int
) -> None:
    issue = series_reads.issue(1)

    answer = series_reads.forecast(1, resolution)
    assert answer["issue"] == {
        "issued_at": "2026-11-09T12:00:00Z",
        "weather_arrived_at": None,
        "slot_at": "2026-11-09T12:00:00Z",
    }
    assert issue.payloads is not None
    payload = public_result(issue.payloads["60"])
    assert answer["result"] == payload
    assert answer["result"]["resolution_minutes"] == 60
    assert answer["result"]["energy_mwh"] == 24 * 76
    assert len(answer["result"]["intervals"]) == 24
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
    assert past["outage_scenario"]["result"]["energy_mwh"] == 0
    for route in ("forecast", "forecast/export"):
        rejected = series_reads.client.get(
            series_reads.path(route), {"date": local_day(-1).isoformat(), "as_issued": "true"}
        )
        assert rejected.status_code == 400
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
        "15"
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
    if resolution == "15":
        issue.payloads["15"] = deepcopy(issue.payloads["60"])
        issue.payloads["15"]["resolution_minutes"] = 15
    result = issue.payloads[resolution]
    result["private_test_value"] = "stored-forecast-body"
    steps = issue.steps
    private = {"version": "open-blend-v7"}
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
    query = {"date": local_day(offset).isoformat(), "resolution_minutes": resolution}
    response = series_reads.client.get(
        series_reads.path("forecast"),
        query,
    )
    assert b"open-blend-v7" not in response.content
    if frozen:
        from pyracast.plants.method_outlook import past_method_issue
        from pyracast.stored_data import DamagedStoredDataError

        assert response.status_code == 200
        issue.refresh_from_db()
        with pytest.raises(DamagedStoredDataError) as damaged:
            past_method_issue(issue, int(resolution))
        assert damaged.value.fault == fault
    else:
        assert response.status_code == 400
        assert response.json()["code"] == "calculation_out_of_range"
        assert set(response.json()) == {"code", "message"}
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error={fault}"]
    assert b"stored-forecast-body" not in response.content
    assert "stored-forecast-body" not in caplog.text
    if damage == "object_flag":
        series_reads.issue(2)
        days = {day["date"]: day for day in series_reads.read("days")["forecast"]}
        assert days[local_day(1).isoformat()]["unavailable_reason"] == "calculation_out_of_range"
        assert days[local_day(1).isoformat()]["rows"] == []
        assert days[local_day(2).isoformat()]["issue"] is not None
    if damaged_window and not frozen:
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
        # Current comparison and current forecast ignore the unused damaged frozen scenario;
        # both the damaged-frozen day and its healthy neighbour stay matched.
        comparison = series_reads.read(
            "performance",
            start_date=local_day(-2).isoformat(),
            end_date=local_day(-1).isoformat(),
        )
        neighbour, current_day = comparison["days"]
        assert comparison["compared_days"] == 2
        assert neighbour["reason"] is None
        assert current_day["reason"] is None
        assert current_day["compared_intervals"] > 0

        current_forecast = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-1).isoformat(), "resolution_minutes": resolution},
        )
        assert current_forecast.status_code == 200
        assert current_forecast.json()["outage_scenario"] is None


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


def test_a_damaged_weather_arrival_leaves_the_issued_forecast_readable(
    series_reads: SeriesReads,
) -> None:
    issue = series_reads.issue(1)
    arrival = "2026-11-09T11:00:00Z"
    stored_again(issue, inputs=issue.inputs | {"weather_arrived_at": arrival})
    before = series_reads.forecast(1)
    assert before["issue"]["weather_arrived_at"] == arrival

    stored_again(issue, inputs=issue.inputs | {"weather_arrived_at": "damaged"})
    after = series_reads.forecast(1)
    assert after["issue"] == before["issue"] | {"weather_arrived_at": None}
    assert after["result"] == before["result"]


def test_an_older_forecast_has_no_assumed_state(series_reads: SeriesReads) -> None:
    series_reads.issue(1)
    assert series_reads.forecast(1)["assumed_state"] is None


def _quarter_payload_from_hourly(hourly: dict[str, Any], day: date, zone: str) -> dict[str, Any]:
    start, end = local_day_bounds(day, zone)
    step = timedelta(minutes=15)
    intervals = []
    cursor = start
    total = 0.0
    while cursor < end:
        stop = cursor + step
        power = float(hourly["limit_mw"])
        energy = power * 0.25
        intervals.append(
            {
                "start": cursor.isoformat(),
                "end": stop.isoformat(),
                "mean_power_mw": power,
                "energy_mwh": energy,
                "partial_energy_mwh": energy,
                "coverage_fraction": 1.0,
                "complete": True,
            }
        )
        total += energy
        cursor = stop
    payload = deepcopy(hourly)
    payload["resolution_minutes"] = 15
    payload["intervals"] = intervals
    payload["energy_mwh"] = total
    payload["partial_energy_mwh"] = total
    payload["quality_flags"] = [
        flag for flag in payload["quality_flags"] if flag != "uniform_mean_proration"
    ]
    return payload


def test_forecast_api_defaults_to_60_refuses_30_and_falls_back_from_15_to_60(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    past_only_60 = series_reads.issue(-1, frozen=True)
    assert past_only_60.payloads is not None
    assert past_only_60.outage_scenarios is not None
    stored_again(
        past_only_60,
        payloads={"60": deepcopy(past_only_60.payloads["60"])},
        outage_scenarios={"60": deepcopy(past_only_60.outage_scenarios["60"])},
    )

    legacy = series_reads.issue(-2, frozen=True)
    assert legacy.payloads is not None
    assert legacy.outage_scenarios is not None
    legacy_30 = deepcopy(legacy.payloads["60"])
    legacy_30["resolution_minutes"] = 30
    legacy_scenario_30 = deepcopy(legacy.outage_scenarios["60"])
    legacy_scenario_30["result"]["resolution_minutes"] = 30
    stored_again(
        legacy,
        payloads={"30": legacy_30, "60": deepcopy(legacy.payloads["60"])},
        outage_scenarios={"30": legacy_scenario_30, "60": deepcopy(legacy.outage_scenarios["60"])},
    )

    live_only_60 = series_reads.issue(0)
    assert live_only_60.payloads is not None
    assert live_only_60.outage_scenarios is not None
    stored_again(
        live_only_60,
        payloads={"60": deepcopy(live_only_60.payloads["60"])},
        outage_scenarios={"60": deepcopy(live_only_60.outage_scenarios["60"])},
    )
    series_reads.outage()

    viewer = User.objects.create_user("interval-viewer")
    Membership.objects.create(
        user=viewer, tenant=series_reads.system.tenant, role=WorkspaceRole.VIEWER
    )
    for actor in (series_reads.system.member, viewer):
        series_reads.client.force_login(actor)
        caplog.clear()

        default_resp = series_reads.client.get(
            series_reads.path("forecast"), {"date": local_day(0).isoformat()}
        )
        assert default_resp.status_code == 200, default_resp.content
        default_body = default_resp.json()
        assert default_body["result"]["resolution_minutes"] == 60
        assert len(default_body["result"]["intervals"]) == 24
        assert default_body["outage_scenario"]["result"]["resolution_minutes"] == 60

        refused_30 = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(0).isoformat(), "resolution_minutes": "30"},
        )
        assert refused_30.status_code == 400

        past_15 = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-1).isoformat(), "resolution_minutes": "15"},
        )
        assert past_15.status_code == 200, past_15.content
        past_body = past_15.json()
        assert past_body["result"]["resolution_minutes"] == 60
        assert len(past_body["result"]["intervals"]) == 24
        assert past_body["outage_scenario"]["result"]["resolution_minutes"] == 60
        assert len(past_body["outage_scenario"]["result"]["intervals"]) == 24

        legacy_15 = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-2).isoformat(), "resolution_minutes": "15"},
        )
        assert legacy_15.status_code == 200, legacy_15.content
        assert legacy_15.json()["result"]["resolution_minutes"] == 60
        assert legacy_15.json()["outage_scenario"]["result"]["resolution_minutes"] == 60

        live_15 = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(0).isoformat(), "resolution_minutes": "15"},
        )
        assert live_15.status_code == 200, live_15.content
        live_body = live_15.json()
        assert live_body["result"]["resolution_minutes"] == 60
        assert len(live_body["result"]["intervals"]) == 24
        assert live_body["outage_scenario"]["result"]["resolution_minutes"] == 60
        assert len(live_body["outage_scenario"]["result"]["intervals"]) == 24

        assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]

    other_tenant = Tenant.objects.create(name="Foreign workspace")
    outsider = User.objects.create_user("interval-outsider")
    Membership.objects.create(user=outsider, tenant=other_tenant, role=WorkspaceRole.ADMIN)
    series_reads.client.force_login(outsider)
    assert (
        series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(0).isoformat(), "resolution_minutes": "15"},
        ).status_code
        == 403
    )
    foreign_url = series_reads.path("forecast").replace(
        f"/tenants/{series_reads.system.tenant.pk}/", f"/tenants/{other_tenant.pk}/"
    )
    assert (
        series_reads.client.get(
            foreign_url,
            {"date": local_day(0).isoformat(), "resolution_minutes": "15"},
        ).status_code
        == 404
    )


def test_forecast_api_serves_quarter_payload_when_present_and_keeps_scenario_aligned(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    zone = series_reads.system.region.timezone
    past = series_reads.issue(-1, frozen=True)
    assert past.payloads is not None
    assert past.outage_scenarios is not None
    past_15 = _quarter_payload_from_hourly(past.payloads["60"], local_day(-1), zone)
    past_scenario_15 = deepcopy(past.outage_scenarios["60"])
    past_scenario_15["result"] = _quarter_payload_from_hourly(
        past.outage_scenarios["60"]["result"], local_day(-1), zone
    )
    stored_again(
        past,
        payloads={"15": past_15, "60": deepcopy(past.payloads["60"])},
        outage_scenarios={"15": past_scenario_15, "60": deepcopy(past.outage_scenarios["60"])},
    )

    live = series_reads.issue(0)
    assert live.payloads is not None
    assert live.outage_scenarios is not None
    live_15 = _quarter_payload_from_hourly(live.payloads["60"], local_day(0), zone)
    stored_again(
        live,
        payloads={"15": live_15, "60": deepcopy(live.payloads["60"])},
        outage_scenarios={"15": None, "60": None},
    )
    series_reads.outage()

    caplog.clear()
    past_resp = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(-1).isoformat(), "resolution_minutes": "15"},
    )
    assert past_resp.status_code == 200, past_resp.content
    past_body = past_resp.json()
    assert past_body["result"]["resolution_minutes"] == 15
    assert len(past_body["result"]["intervals"]) == 96
    assert all(
        datetime.fromisoformat(row["end"]) - datetime.fromisoformat(row["start"])
        == timedelta(minutes=15)
        for row in past_body["result"]["intervals"]
    )
    assert past_body["outage_scenario"]["result"]["resolution_minutes"] == 15
    assert len(past_body["outage_scenario"]["result"]["intervals"]) == 96

    live_resp = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": local_day(0).isoformat(), "resolution_minutes": "15"},
    )
    assert live_resp.status_code == 200, live_resp.content
    live_body = live_resp.json()
    assert live_body["result"]["resolution_minutes"] == 15
    assert (
        live_body["outage_scenario"]["result"]["resolution_minutes"]
        == live_body["result"]["resolution_minutes"]
    )
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]


@pytest.mark.parametrize(
    ("damage", "offset", "fault"),
    [
        ("none_15", 1, "TypeError"),
        ("corrupt_15", 1, "TypeError"),
        ("missing_60", 1, "KeyError"),
        ("payloads_not_object", 1, "TypeError"),
        ("corrupt_60_on_fallback", 1, "TypeError"),
        ("missing_60_scenario_on_fallback", -1, "KeyError"),
        ("scenarios_not_object_on_fallback", -1, "TypeError"),
    ],
)
def test_fallback_never_masks_genuine_stored_data_damage(
    series_reads: SeriesReads,
    damage: str,
    offset: int,
    fault: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    issue = series_reads.issue(offset, frozen=offset < 0)
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    valid_60 = deepcopy(issue.payloads["60"])
    if damage == "none_15":
        stored_again(issue, payloads={"15": None, "60": valid_60})
    elif damage == "corrupt_15":
        corrupt = deepcopy(valid_60)
        corrupt["resolution_minutes"] = 15
        corrupt["intervals"] = "damaged"
        stored_again(issue, payloads={"15": corrupt, "60": valid_60})
    elif damage == "missing_60":
        stored_again(issue, payloads={})
    elif damage == "payloads_not_object":
        stored_again(issue, payloads=[])
    elif damage == "corrupt_60_on_fallback":
        corrupt_60 = deepcopy(valid_60)
        corrupt_60["intervals"] = "damaged"
        stored_again(issue, payloads={"60": corrupt_60})
    elif damage == "missing_60_scenario_on_fallback":
        stored_again(issue, payloads={"60": valid_60}, outage_scenarios={})
    elif damage == "scenarios_not_object_on_fallback":
        stored_again(issue, payloads={"60": valid_60}, outage_scenarios=[])

    caplog.clear()
    query = {"date": local_day(offset).isoformat(), "resolution_minutes": "15"}
    response = series_reads.client.get(
        series_reads.path("forecast"),
        query,
    )
    if "scenario" in damage:
        from pyracast.plants.method_outlook import past_method_issue
        from pyracast.stored_data import DamagedStoredDataError

        assert response.status_code == 200
        issue.refresh_from_db()
        with pytest.raises(DamagedStoredDataError) as scenario_damage:
            past_method_issue(issue, 15)
        assert scenario_damage.value.fault == fault
        return
    if damage in {"missing_60", "payloads_not_object"}:
        from pyracast.plants.method_outlook import (
            method_outlook,
            past_method_issue,
            retrospective_value,
        )
        from pyracast.stored_data import DamagedStoredDataError

        assert response.status_code == 200
        body = response.json()
        assert body["freshness"] == "missing"
        assert body["result"] is None
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=TypeError"]
        with pytest.raises(DamagedStoredDataError) as outlook_damage:
            method_outlook(
                series_reads.plant,
                issue,
                local_day(offset),
                NOW,
                resolution_minutes=15,
                past=False,
                selection=None,
            )
        assert outlook_damage.value.fault == fault
        with pytest.raises(DamagedStoredDataError) as past_damage:
            past_method_issue(issue, 15)
        assert past_damage.value.fault == fault
        with pytest.raises(DamagedStoredDataError) as retro_damage:
            retrospective_value(issue, 15)
        assert retro_damage.value.fault == fault
        return
    assert response.status_code == 400
    assert response.json()["code"] == "calculation_out_of_range"
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [f"method_issue:{issue.pk} error={fault}"]


def test_interval_helpers_and_caller_validation_stay_outside_damage_decoding(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    from django.core.exceptions import ValidationError

    from pyracast.accounts.authorization import Member
    from pyracast.plants.comparison_figure import comparison_figure
    from pyracast.plants.intervals import require_forecast_interval, select_interval_payload
    from pyracast.plants.method_outlook import (
        issued_day,
        method_outlook,
        past_method_issue,
        retrospective_value,
    )
    from pyracast.plants.plant_days import plant_days

    assert require_forecast_interval(15) == 15
    assert require_forecast_interval(60) == 60
    for invalid in (30, True):
        with pytest.raises(ValueError, match="15 or 60"):
            require_forecast_interval(invalid)

    with pytest.raises(TypeError, match="not an object"):
        select_interval_payload([], 15)
    assert select_interval_payload({"15": {"k": 1}, "60": {"k": 2}}, 15) == (15, {"k": 1})
    assert select_interval_payload({"60": {"k": 2}}, 15) == (60, {"k": 2})
    with pytest.raises(KeyError):
        select_interval_payload({}, 15)
    with pytest.raises(KeyError):
        select_interval_payload({"15": {"k": 1}}, 15)
    with pytest.raises(KeyError):
        select_interval_payload({"15": {"k": 1}}, 60)
    with pytest.raises(KeyError):
        select_interval_payload({"60": {"k": 2}}, 30)

    issue = series_reads.issue(1)
    caplog.clear()
    with pytest.raises(ValidationError):
        past_method_issue(issue, 30)
    with pytest.raises(ValidationError):
        retrospective_value(issue, 30)
    with pytest.raises(ValidationError):
        issued_day(issue, None, 30)
    with pytest.raises(ValidationError):
        method_outlook(
            series_reads.plant,
            issue,
            local_day(1),
            NOW,
            resolution_minutes=30,
            past=False,
            selection=None,
        )
    with pytest.raises(ValidationError):
        comparison_figure(issue, context="performance", resolution_minutes=30)
    with pytest.raises(ValidationError):
        plant_days(
            Member(series_reads.system.member),
            series_reads.system.tenant.pk,
            series_reads.system.region.pk,
            series_reads.plant.pk,
            resolution_minutes=30,
        )
    days = plant_days(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        resolution_minutes=15,
    )
    assert any(day.date == local_day(1) and day.issue is not None for day in days.forecast)
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]

    for bad_payloads, expected_error in (({}, "KeyError"), ([], "TypeError")):
        retro = series_reads.retrospective(-3, datetime(2026, 11, 9, 10).time())
        stored_again(retro, payloads=bad_payloads)
        caplog.clear()
        response = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-3).isoformat(), "resolution_minutes": "15"},
        )
        assert response.status_code == 200
        assert response.json()["retrospective"] is None
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{retro.pk} error={expected_error}"]
        retro.delete()


@pytest.mark.parametrize(
    ("case", "offset", "queries", "expected_fault"),
    [
        ("normal_60_says_15", 1, ("60", "15"), "ValueError"),
        ("normal_15_says_60", 1, ("15",), "ValueError"),
        ("missing_resolution_in_60", 1, ("60", "15"), "KeyError"),
        ("scenario_60_says_15", -1, ("60", "15"), "ValueError"),
        ("scenario_15_says_60", -1, ("15",), "ValueError"),
        ("missing_resolution_in_scenario", -1, ("60", "15"), "KeyError"),
    ],
)
def test_mismatched_stored_resolution_in_payload_or_frozen_scenario_is_damaged(
    series_reads: SeriesReads,
    case: str,
    offset: int,
    queries: tuple[str, ...],
    expected_fault: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.plants.method_outlook import retrospective_value
    from pyracast.stored_data import DamagedStoredDataError

    zone = series_reads.system.region.timezone
    issue = series_reads.issue(offset, frozen=offset < 0)
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    valid_60 = deepcopy(issue.payloads["60"])
    valid_scenario_60 = deepcopy(issue.outage_scenarios["60"])
    if case == "normal_60_says_15":
        bad_60 = deepcopy(valid_60)
        bad_60["resolution_minutes"] = 15
        stored_again(issue, payloads={"60": bad_60})
    elif case == "normal_15_says_60":
        bad_15 = _quarter_payload_from_hourly(valid_60, local_day(offset), zone)
        bad_15["resolution_minutes"] = 60
        stored_again(issue, payloads={"15": bad_15, "60": valid_60})
    elif case == "missing_resolution_in_60":
        bad_60 = deepcopy(valid_60)
        del bad_60["resolution_minutes"]
        stored_again(issue, payloads={"60": bad_60})
    elif case == "scenario_60_says_15":
        bad_scenario_60 = deepcopy(valid_scenario_60)
        bad_scenario_60["result"]["resolution_minutes"] = 15
        stored_again(issue, outage_scenarios={"60": bad_scenario_60})
    elif case == "scenario_15_says_60":
        valid_15 = _quarter_payload_from_hourly(valid_60, local_day(offset), zone)
        bad_scenario_15 = deepcopy(valid_scenario_60)
        bad_scenario_15["result"] = _quarter_payload_from_hourly(
            valid_scenario_60["result"], local_day(offset), zone
        )
        bad_scenario_15["result"]["resolution_minutes"] = 60
        stored_again(
            issue,
            payloads={"15": valid_15, "60": valid_60},
            outage_scenarios={"15": bad_scenario_15, "60": valid_scenario_60},
        )
    elif case == "missing_resolution_in_scenario":
        bad_scenario_60 = deepcopy(valid_scenario_60)
        del bad_scenario_60["result"]["resolution_minutes"]
        stored_again(issue, outage_scenarios={"60": bad_scenario_60})

    for asked in queries:
        caplog.clear()
        query = {"date": local_day(offset).isoformat(), "resolution_minutes": asked}
        response = series_reads.client.get(
            series_reads.path("forecast"),
            query,
        )
        if "scenario" in case:
            from pyracast.plants.method_outlook import past_method_issue

            assert response.status_code == 200
            issue.refresh_from_db()
            with pytest.raises(DamagedStoredDataError) as damaged_scenario:
                past_method_issue(issue, int(asked))
            assert damaged_scenario.value.fault == expected_fault
            continue
        assert response.status_code == 400, (case, asked, response.content)
        assert response.json()["code"] == "calculation_out_of_range"
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error={expected_fault}"]

    if case == "normal_60_says_15":
        retro = series_reads.retrospective(-3, datetime(2026, 11, 9, 10).time())
        assert retro.payloads is not None
        bad_retro = deepcopy(retro.payloads["60"])
        bad_retro["resolution_minutes"] = 15
        stored_again(retro, payloads={"60": bad_retro})
        retro.refresh_from_db()
        with pytest.raises(DamagedStoredDataError) as damage:
            retrospective_value(retro, 60)
        assert damage.value.fault == "ValueError"
        with pytest.raises(DamagedStoredDataError) as fallback_damage:
            retrospective_value(retro, 15)
        assert fallback_damage.value.fault == "ValueError"


def test_issue_without_valid_60_payload_is_damaged_at_both_15_and_60(
    series_reads: SeriesReads, caplog: pytest.LogCaptureFixture
) -> None:
    from pyracast.plants.comparison_figure import comparison_figure
    from pyracast.plants.day_reason import DayReason
    from pyracast.plants.intervals import select_interval_payload
    from pyracast.plants.method_outlook import (
        method_outlook,
        past_method_issue,
        retrospective_value,
    )
    from pyracast.stored_data import DamagedStoredDataError

    zone = series_reads.system.region.timezone
    issue = series_reads.issue(-1, frozen=True)
    assert issue.payloads is not None
    assert issue.outage_scenarios is not None
    valid_60 = deepcopy(issue.payloads["60"])
    valid_scenario_60 = deepcopy(issue.outage_scenarios["60"])
    valid_15 = _quarter_payload_from_hourly(valid_60, local_day(-1), zone)
    scenario_15 = deepcopy(valid_scenario_60)
    scenario_15["result"] = _quarter_payload_from_hourly(
        valid_scenario_60["result"], local_day(-1), zone
    )
    stored_again(
        issue,
        payloads={"15": valid_15},
        outage_scenarios={"15": scenario_15},
    )
    issue.refresh_from_db()

    for asked in (15, 60):
        with pytest.raises(KeyError):
            select_interval_payload({"15": valid_15}, asked)
        with pytest.raises(DamagedStoredDataError) as past_damage:
            past_method_issue(issue, asked)
        assert past_damage.value.fault == "KeyError"
        with pytest.raises(DamagedStoredDataError) as outlook_damage:
            method_outlook(
                series_reads.plant,
                issue,
                local_day(-1),
                NOW,
                resolution_minutes=asked,
                past=True,
                selection=None,
            )
        assert outlook_damage.value.fault == "KeyError"
        with pytest.raises(DamagedStoredDataError) as retro_damage:
            retrospective_value(issue, asked)
        assert retro_damage.value.fault == "KeyError"
        caplog.clear()
        fig = comparison_figure(issue, context="performance", resolution_minutes=asked)
        assert fig.energy_mwh is None
        assert fig.reason == DayReason.INVALID_FORECAST_DATA
        assert fig.resolution_minutes is None
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=KeyError"]

        caplog.clear()
        response = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-1).isoformat(), "resolution_minutes": str(asked)},
        )
        assert response.status_code == 200
        assert response.json()["freshness"] == "missing"
        assert response.json()["result"] is None
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=TypeError"]

    corrupt_60 = deepcopy(valid_60)
    corrupt_60["intervals"] = "damaged"
    stored_again(
        issue,
        payloads={"15": valid_15, "60": corrupt_60},
        outage_scenarios={"15": scenario_15, "60": valid_scenario_60},
    )
    for asked in (15, 60):
        caplog.clear()
        response = series_reads.client.get(
            series_reads.path("forecast"),
            {"date": local_day(-1).isoformat(), "resolution_minutes": str(asked)},
        )
        assert response.status_code == 400
        assert response.json()["code"] == "calculation_out_of_range"
        assert [
            record.getMessage().split("record=")[-1]
            for record in caplog.records
            if "forecast_read_fault" in record.getMessage()
        ] == [f"method_issue:{issue.pk} error=TypeError"]


def test_day_outlook_and_method_outlook_default_to_60_minutes_keyword_only(
    series_reads: SeriesReads,
) -> None:
    from typing import cast

    from pyracast.plants.history import day_outlook
    from pyracast.plants.issue_choice import Chosen
    from pyracast.plants.method_outlook import method_outlook

    zone = series_reads.system.region.timezone
    for offset, past in ((1, False), (-1, True)):
        day = local_day(offset)
        issue = series_reads.issue(offset, frozen=past)
        assert issue.payloads is not None
        assert issue.outage_scenarios is not None
        valid_60 = deepcopy(issue.payloads["60"])
        valid_15 = _quarter_payload_from_hourly(valid_60, day, zone)
        scenario_60 = deepcopy(issue.outage_scenarios["60"])
        scenario_15 = deepcopy(scenario_60)
        if scenario_15 is not None:
            scenario_15["result"] = _quarter_payload_from_hourly(scenario_15["result"], day, zone)
        stored_again(
            issue,
            payloads={"15": valid_15, "60": valid_60},
            outage_scenarios={"15": scenario_15, "60": scenario_60},
        )
        issue.refresh_from_db()
        chosen = Chosen(issue, None)

        default_day = day_outlook(series_reads.plant, day, NOW, chosen=chosen)
        explicit_60_day = day_outlook(
            series_reads.plant, day, NOW, resolution_minutes=60, chosen=chosen
        )
        explicit_15_day = day_outlook(
            series_reads.plant, day, NOW, resolution_minutes=15, chosen=chosen
        )
        assert default_day == explicit_60_day
        assert cast(dict[str, Any], default_day["result"])["resolution_minutes"] == 60
        assert cast(dict[str, Any], explicit_15_day["result"])["resolution_minutes"] == 15

        default_method = method_outlook(
            series_reads.plant, issue, day, NOW, past=past, selection=None
        )
        explicit_60_method = method_outlook(
            series_reads.plant, issue, day, NOW, resolution_minutes=60, past=past, selection=None
        )
        explicit_15_method = method_outlook(
            series_reads.plant, issue, day, NOW, resolution_minutes=15, past=past, selection=None
        )
        assert default_method == explicit_60_method
        assert default_method["result"]["resolution_minutes"] == 60
        assert explicit_15_method["result"]["resolution_minutes"] == 15

        with pytest.raises(TypeError):
            cast(Any, day_outlook)(series_reads.plant, day, 60, NOW, chosen=chosen)
        with pytest.raises(TypeError):
            cast(Any, method_outlook)(
                series_reads.plant, issue, day, 60, NOW, past=past, selection=None
            )


@pytest.mark.parametrize(
    "corruption",
    [
        "empty_intervals",
        "gap_between_quarters",
        "overlap_between_quarters",
        "incomplete_day_coverage",
        "wrong_quarter_duration",
        "negative_energy",
        "mismatched_mean_power",
    ],
)
def test_corrupt_quarter_intervals_are_rejected_as_damaged_stored_data(
    series_reads: SeriesReads,
    corruption: str,
    caplog: pytest.LogCaptureFixture,
) -> None:
    zone = series_reads.system.region.timezone
    day = local_day(1)
    issue = series_reads.issue(1)
    assert issue.payloads is not None
    valid_60 = deepcopy(issue.payloads["60"])
    bad_15 = _quarter_payload_from_hourly(valid_60, day, zone)

    if corruption == "empty_intervals":
        bad_15["intervals"] = []
    elif corruption == "gap_between_quarters":
        del bad_15["intervals"][10]
    elif corruption == "overlap_between_quarters":
        bad_15["intervals"][10]["start"] = bad_15["intervals"][9]["start"]
        bad_15["intervals"][10]["end"] = bad_15["intervals"][9]["end"]
    elif corruption == "incomplete_day_coverage":
        bad_15["intervals"] = bad_15["intervals"][:-1]
    elif corruption == "wrong_quarter_duration":
        end_dt = datetime.fromisoformat(bad_15["intervals"][10]["start"]) + timedelta(minutes=10)
        bad_15["intervals"][10]["end"] = end_dt.isoformat()
        bad_15["intervals"][11]["start"] = end_dt.isoformat()
    elif corruption == "negative_energy":
        bad_15["intervals"][10]["energy_mwh"] = -1.0
        bad_15["intervals"][10]["mean_power_mw"] = -4.0
    elif corruption == "mismatched_mean_power":
        bad_15["intervals"][10]["mean_power_mw"] = (
            float(bad_15["intervals"][10]["energy_mwh"]) * 4.0 + 1.0
        )

    stored_again(issue, payloads={"15": bad_15, "60": valid_60})

    caplog.clear()
    response = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": day.isoformat(), "resolution_minutes": "15"},
    )
    assert response.status_code == 400, (corruption, response.content)
    assert response.json()["code"] == "calculation_out_of_range"
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [f"method_issue:{issue.pk} error=ValueError"]


def test_quarter_payload_without_day_bounds_is_damaged_while_hourly_still_serves(
    series_reads: SeriesReads,
    caplog: pytest.LogCaptureFixture,
) -> None:
    zone = series_reads.system.region.timezone
    day = local_day(1)
    issue = series_reads.issue(1)
    assert issue.payloads is not None
    valid_60 = deepcopy(issue.payloads["60"])
    bad_15 = _quarter_payload_from_hourly(valid_60, day, zone)
    del bad_15["start"]
    del bad_15["end"]
    stored_again(issue, payloads={"15": bad_15, "60": valid_60})

    caplog.clear()
    response_15 = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": day.isoformat(), "resolution_minutes": "15"},
    )
    assert response_15.status_code == 400, response_15.content
    assert response_15.json()["code"] == "calculation_out_of_range"
    assert [
        record.getMessage().split("record=")[-1]
        for record in caplog.records
        if "forecast_read_fault" in record.getMessage()
    ] == [f"method_issue:{issue.pk} error=KeyError"]

    caplog.clear()
    response_60 = series_reads.client.get(
        series_reads.path("forecast"),
        {"date": day.isoformat(), "resolution_minutes": "60"},
    )
    assert response_60.status_code == 200, response_60.content
    body_60 = response_60.json()
    assert body_60["result"]["resolution_minutes"] == 60
    assert len(body_60["result"]["intervals"]) == 24
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]


def test_plant_forecast_read_defaults_to_plant_interval_and_falls_back_to_hourly(
    series_reads: SeriesReads,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from pyracast.accounts.authorization import Member
    from pyracast.plants.operations import set_plant_forecast_interval
    from tests.support.incidents import incident

    zone = series_reads.system.region.timezone
    live_day = local_day(1)
    past_day = local_day(-1)
    retro_day = local_day(-3)
    fallback_day = local_day(0)

    live_issue = series_reads.issue(1)
    past_issue = series_reads.issue(-1, frozen=True)
    fallback_issue = series_reads.issue(0)
    retro_issue = series_reads.retrospective(-3, datetime(2026, 11, 9, 10).time())

    # Give live, archived, and retrospective issues asymmetric quarters; keep fallback 60-only.
    for target_issue, target_day, with_frozen_scenario in (
        (live_issue, live_day, False),
        (past_issue, past_day, True),
        (retro_issue, retro_day, False),
    ):
        assert target_issue.payloads is not None
        hourly = deepcopy(target_issue.payloads["60"])
        quarters = _quarter_payload_from_hourly(hourly, target_day, zone)
        asymmetric_mw = (2.0, 6.0, 10.0, 14.0)
        for index, row in enumerate(quarters["intervals"]):
            power = asymmetric_mw[index % 4]
            row["mean_power_mw"] = power
            row["energy_mwh"] = power * 0.25
            row["partial_energy_mwh"] = power * 0.25
        scenarios = deepcopy(target_issue.outage_scenarios)
        if with_frozen_scenario and scenarios is not None and scenarios.get("60") is not None:
            sc_15 = deepcopy(scenarios["60"])
            sc_15["result"] = deepcopy(quarters)
            for row in sc_15["result"]["intervals"]:
                row["mean_power_mw"] = 0.0
                row["energy_mwh"] = 0.0
                row["partial_energy_mwh"] = 0.0
            scenarios["15"] = sc_15
        elif scenarios is not None:
            scenarios["15"] = None
        stored_again(
            target_issue, payloads={"15": quarters, "60": hourly}, outage_scenarios=scenarios
        )

    assert fallback_issue.payloads is not None
    stored_again(
        fallback_issue,
        payloads={"60": deepcopy(fallback_issue.payloads["60"])},
        outage_scenarios={"60": deepcopy((fallback_issue.outage_scenarios or {}).get("60"))},
    )

    # Active full outage spanning live_day to verify quarter outage scenario on live read.
    start_live, _end_live = local_day_bounds(live_day, zone)
    incident(series_reads.system, series_reads.plant, start_live - timedelta(days=2), None)

    # Hourly plant (default 60): omitted resolution_minutes serves 60 even when "15" exists.
    hourly_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": live_day.isoformat()}
    )
    assert hourly_resp.status_code == 200, hourly_resp.content
    assert hourly_resp.json()["result"]["resolution_minutes"] == 60
    assert len(hourly_resp.json()["result"]["intervals"]) == 24

    # Switch plant to 15-minute interval.
    set_plant_forecast_interval(
        Member(series_reads.system.member),
        series_reads.system.tenant.pk,
        series_reads.system.region.pk,
        series_reads.plant.pk,
        15,
    )

    # Omitted resolution_minutes on live, archived, and retrospective days serves 15.
    caplog.clear()
    live_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": live_day.isoformat()}
    )
    assert live_resp.status_code == 200, live_resp.content
    live_body = live_resp.json()
    assert live_body["result"]["resolution_minutes"] == 15
    assert len(live_body["result"]["intervals"]) == 96
    assert [row["mean_power_mw"] for row in live_body["result"]["intervals"][:4]] == [
        2.0,
        6.0,
        10.0,
        14.0,
    ]
    assert live_body["outage_scenario"] is not None
    assert live_body["outage_scenario"]["result"]["resolution_minutes"] == 15
    assert len(live_body["outage_scenario"]["result"]["intervals"]) == 96

    past_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": past_day.isoformat()}
    )
    assert past_resp.status_code == 200, past_resp.content
    assert past_resp.json()["result"]["resolution_minutes"] == 15
    assert len(past_resp.json()["result"]["intervals"]) == 96

    retro_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": retro_day.isoformat()}
    )
    assert retro_resp.status_code == 200, retro_resp.content
    assert retro_resp.json()["retrospective"]["resolution_minutes"] == 15
    assert len(retro_resp.json()["retrospective"]["intervals"]) == 96

    # Fallback day without "15" serves 60 cleanly with zero damage logs.
    fallback_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": fallback_day.isoformat()}
    )
    assert fallback_resp.status_code == 200, fallback_resp.content
    assert fallback_resp.json()["result"]["resolution_minutes"] == 60
    assert len(fallback_resp.json()["result"]["intervals"]) == 24
    assert not [r for r in caplog.records if "forecast_read_fault" in r.getMessage()]

    # Explicit ?resolution_minutes=60 and ?resolution_minutes=15 overrides still work.
    explicit_60 = series_reads.client.get(
        series_reads.path("forecast"), {"date": live_day.isoformat(), "resolution_minutes": "60"}
    )
    assert explicit_60.status_code == 200
    assert explicit_60.json()["result"]["resolution_minutes"] == 60

    explicit_15 = series_reads.client.get(
        series_reads.path("forecast"), {"date": live_day.isoformat(), "resolution_minutes": "15"}
    )
    assert explicit_15.status_code == 200
    assert explicit_15.json()["result"]["resolution_minutes"] == 15

    # Blank, repeated, and unsupported query params are rejected with 400.
    for query in (
        f"?date={live_day.isoformat()}&resolution_minutes=",
        f"?date={live_day.isoformat()}&resolution_minutes=15&resolution_minutes=60",
        f"?date={live_day.isoformat()}&resolution_minutes=30",
    ):
        bad = series_reads.client.get(f"{series_reads.path('forecast')}{query}")
        assert bad.status_code == 400, (query, bad.content)

    # Corrupt present "15" still fails as DamagedStoredDataError (400 calculation_out_of_range).
    assert live_issue.payloads is not None
    corrupt_15 = deepcopy(live_issue.payloads["15"])
    corrupt_15["intervals"] = "damaged"
    stored_again(live_issue, payloads={"15": corrupt_15, "60": live_issue.payloads["60"]})
    caplog.clear()
    damaged_resp = series_reads.client.get(
        series_reads.path("forecast"), {"date": live_day.isoformat()}
    )
    assert damaged_resp.status_code == 400
    assert damaged_resp.json()["code"] == "calculation_out_of_range"
    assert any("forecast_read_fault" in r.getMessage() for r in caplog.records)
